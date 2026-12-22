"""Stratum-lite: the mining pool server (TCP port 3333).

Miners and the server talk in JSON, one message per line. It is
plaintext on purpose, so students can read it in Wireshark.
It looks like real Stratum v1. docs/protocol.md lists the differences.

Flow for one miner:
  1. mining.subscribe   -> we answer with a session id and an extranonce
  2. mining.authorize   -> rig id + rig key. We check them.
  3. we send mining.set_difficulty, rig.config and mining.notify (a job)
  4. the miner sends mining.submit for every share it finds
  5. every 30 s: the miner sends rig.flags and rig.status
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import chain
import tx as txmod
from chain import Block, BlockError, Chain
from db import Database

log = logging.getLogger("stratum")

RIG_CLASSES = ("dedicated", "city")
RIG_ID_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789-"
RIG_ID_MAX = 20
WORKER_MAX = 32
MAX_JOBS_KEPT = 8            # old jobs we still accept shares for
MAX_FLAGS_REPORTED = 64      # most flag files one report may list
FLAG_NAME_MAX = 32
FLAG_TOKEN_MAX = 128
STATUS_TEXT_MAX = 80
VARDIFF_WINDOW_SECONDS = 30  # look at shares over about 30 seconds
VARDIFF_MAX_SHARES = 20      # ...or retarget sooner after this many shares
VARDIFF_MAX_CHANGE = 4       # share difficulty changes at most 4x at a time
MAX_SEND_BUFFER = 1_000_000  # bytes waiting for a slow miner before we drop it

# Error codes. Same numbers as real Stratum v1.
ERR_OTHER = 20
ERR_JOB_NOT_FOUND = 21
ERR_DUPLICATE = 22
ERR_LOW_DIFFICULTY = 23
ERR_UNAUTHORIZED = 24
ERR_NOT_SUBSCRIBED = 25


# ---------- Rig registry ----------
# Rigs live in the database and are managed on the admin site / coinctl.
# rigs.toml is read only ONCE, to fill an empty registry on the first start.

class RigFileError(ValueError):
    """Something is wrong in rigs.toml."""


@dataclass(frozen=True)
class Rig:
    """One registered Pi."""

    rig_id: str
    key_hash: str                     # sha256 of the rig key (we never keep the key)
    rig_class: str
    city_system: str = ""
    workers: int | None = None        # None = default for the class
    paused: bool = False
    temp_pause_c: int | None = None   # None = use the live param
    temp_resume_c: int | None = None
    max_flags: int | None = None      # game settings (Phase 6)
    payout_pct: int = 100
    blackout: bool = False
    health_paused: bool = False       # paused by a service check, not by the instructor


def hash_rig_key(key: str) -> str:
    """We store only a hash, so a stolen database does not give away rig keys."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def new_rig_key() -> str:
    """A fresh random rig key (shown to the instructor once)."""
    return secrets.token_hex(16)


def rig_from_row(row: dict) -> Rig:
    """Build a Rig from a database row."""
    return Rig(
        rig_id=row["rig_id"],
        key_hash=row["key_hash"],
        rig_class=row["rig_class"],
        city_system=row["city_system"],
        workers=row["workers"],
        paused=bool(row["paused"]),
        temp_pause_c=row["temp_pause_c"],
        temp_resume_c=row["temp_resume_c"],
        max_flags=row["max_flags"],
        payout_pct=row["payout_pct"],
        blackout=bool(row["blackout"]),
        health_paused=bool(row["health_paused"]),
    )


def rig_to_row(rig: Rig, created_at: int) -> dict:
    """The database row for a Rig."""
    return {
        "rig_id": rig.rig_id, "key_hash": rig.key_hash, "rig_class": rig.rig_class,
        "city_system": rig.city_system, "workers": rig.workers, "paused": int(rig.paused),
        "temp_pause_c": rig.temp_pause_c, "temp_resume_c": rig.temp_resume_c,
        "max_flags": rig.max_flags, "payout_pct": rig.payout_pct,
        "blackout": int(rig.blackout), "created_at": created_at,
        "health_paused": int(rig.health_paused),
    }


def is_rig_id(text: str) -> bool:
    """Rig ids are short: lowercase letters, digits and dashes."""
    if len(text) == 0 or len(text) > RIG_ID_MAX or text[0] == "-":
        return False
    for char in text:
        if char not in RIG_ID_CHARS:
            return False
    return True


def _optional_int(rig_id: str, data: dict, name: str, low: int, high: int) -> int | None:
    """Read an optional whole number from a rig's settings."""
    if name not in data:
        return None
    value = data[name]
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise RigFileError(f"rig {rig_id}: {name} must be a whole number from {low} to {high}")
    return value


def _make_rig(rig_id: str, data: Any) -> Rig:
    """Check one [rigs.NAME] section and build a Rig."""
    if not is_rig_id(rig_id):
        raise RigFileError(f"bad rig id {rig_id!r}: use a-z, 0-9 and -, at most {RIG_ID_MAX}")
    if not isinstance(data, dict):
        raise RigFileError(f"rig {rig_id}: settings must be a table")
    key = data.get("key", "")
    if not isinstance(key, str) or len(key) < 16:
        raise RigFileError(f"rig {rig_id}: key must be at least 16 characters")
    rig_class = data.get("class", "dedicated")
    if rig_class not in RIG_CLASSES:
        raise RigFileError(f"rig {rig_id}: class must be dedicated or city")
    paused = data.get("paused", False)
    if not isinstance(paused, bool):
        raise RigFileError(f"rig {rig_id}: paused must be true or false")
    return Rig(
        rig_id=rig_id,
        key_hash=hash_rig_key(key),
        rig_class=rig_class,
        city_system=str(data.get("city_system", "")),
        workers=_optional_int(rig_id, data, "workers", 0, 64),
        paused=paused,
        temp_pause_c=_optional_int(rig_id, data, "temp_pause_c", 40, 79),
        temp_resume_c=_optional_int(rig_id, data, "temp_resume_c", 30, 78),
    )


def load_rigs(path: Path) -> dict[str, Rig]:
    """Read rigs.toml. A missing file means no rigs yet."""
    if not path.exists():
        log.warning("No rigs file at %s. No rig can log in.", path)
        return {}
    with open(path, "rb") as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as err:
            raise RigFileError(f"{path}: {err}") from None
    rigs: dict[str, Rig] = {}
    for rig_id, settings in data.get("rigs", {}).items():
        rigs[rig_id] = _make_rig(rig_id, settings)
    return rigs


# ---------- Sessions and jobs ----------

@dataclass(eq=False)
class Job:
    """One piece of work we sent to one miner."""

    job_id: str
    block: Block          # the block template; nonce is still 0
    share_target: int
    session: Session
    seen_nonces: set[int] = field(default_factory=set)


@dataclass(eq=False)
class Session:
    """One miner connection."""

    session_id: str
    extranonce1: str
    writer: asyncio.StreamWriter
    peer: str
    share_difficulty: int
    subscribed: bool = False
    username: str = ""          # like "pi03.main"
    worker: str = ""            # like "main"
    rig: Rig | None = None      # None for a personal miner
    payout_to: str = ""         # coinbase address for this session's blocks
    jobs: dict[str, Job] = field(default_factory=dict)
    sent_difficulty: int = 0
    last_config: dict | None = None
    shares_ok: int = 0
    shares_bad: int = 0
    blocks: int = 0
    vardiff_start: float = 0.0
    vardiff_shares: int = 0
    flags: list = field(default_factory=list)
    status: dict = field(default_factory=dict)

    @property
    def authorized(self) -> bool:
        return self.payout_to != ""

    def name(self) -> str:
        """Who this is, for log lines."""
        if self.rig is not None:
            return f"rig {self.rig.rig_id} (worker {self.worker})"
        if self.authorized:
            return f"personal miner {self.payout_to[:12]}..."
        return f"connection from {self.peer}"


class StratumError(Exception):
    """Send this error back to the miner."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# Called after a new block is added: (block, how it was added, the session that found it)
BlockCallback = Callable[[Block, str, Session], None]


class StratumServer:
    """The pool. Hands out jobs, checks shares, and turns good ones into blocks."""

    def __init__(self, the_chain: Chain, db: Database, rigs: dict[str, Rig],
                 start_share_difficulty: int, max_line_bytes: int,
                 on_block: BlockCallback | None = None) -> None:
        self.chain = the_chain
        self.db = db
        self.rigs = rigs
        self.start_share_difficulty = max(1, start_share_difficulty)
        self.max_line_bytes = max_line_bytes
        self.on_block = on_block
        self.sessions: set[Session] = set()
        self.all_jobs: dict[str, Job] = {}   # every live job, for the share-stealing lab
        self.job_counter = 0
        self.server: asyncio.AbstractServer | None = None
        # Whole-network pause. A server setting, never stored on-chain.
        self.network_paused = False
        # The game's flag judge: called as on_flags(rig_id, flags). None = no game.
        self.on_flags: Callable[[str, list], None] | None = None
        # IPs the instructor banned from the pool (ip -> reason).
        self.banned_ips: dict[str, str] = {}
        # Where block templates get their txs (the mempool). None = coinbase only.
        self.tx_source: Callable[[], list[txmod.Transaction]] | None = None

    # ---------- Starting and stopping ----------

    async def start(self, host: str, port: int) -> None:
        """Open the TCP port and start the job refresh timer."""
        self.server = await asyncio.start_server(
            self._handle_client, host, port, limit=self.max_line_bytes)
        asyncio.get_running_loop().create_task(self._refresh_loop())

    def port(self) -> int:
        """The port we really got (useful when started on port 0 in tests)."""
        assert self.server is not None
        return self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
        for session in list(self.sessions):
            session.writer.close()

    def connected_rigs(self) -> list[str]:
        """Rig ids with at least one logged-in connection."""
        names = set()
        for session in self.sessions:
            if session.rig is not None:
                names.add(session.rig.rig_id)
        return sorted(names)

    # ---------- One connection ----------

    async def _handle_client(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        """Read lines from one miner until it leaves."""
        peer = writer.get_extra_info("peername")
        session = Session(
            session_id=secrets.token_hex(4),
            extranonce1=secrets.token_hex(4),
            writer=writer,
            peer=str(peer[0]) if peer else "?",
            share_difficulty=self.start_share_difficulty,
            vardiff_start=time.time(),
        )
        if session.peer in self.banned_ips:
            log.info("Refused banned IP %s", session.peer)
            writer.close()
            return
        self.sessions.add(session)
        try:
            await self._read_loop(session, reader)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._forget(session)
            writer.close()
            if session.authorized:
                log.info("%s disconnected", session.name())

    async def _read_loop(self, session: Session, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await reader.readline()
            except ValueError:
                log.warning("%s sent a line that is too long. Dropping it.", session.name())
                return
            if not line:
                return
            self._handle_line(session, line)
            await self._drain(session)

    async def _drain(self, session: Session) -> None:
        """Wait for data to reach the miner, but drop miners that never read."""
        transport = session.writer.transport
        if transport.get_write_buffer_size() > MAX_SEND_BUFFER:
            log.warning("%s is not reading. Dropping it.", session.name())
            session.writer.close()
            return
        await session.writer.drain()

    def _forget(self, session: Session) -> None:
        """Remove a closed session and its jobs."""
        self.sessions.discard(session)
        for job_id in session.jobs:
            self.all_jobs.pop(job_id, None)
        session.jobs.clear()

    def _handle_line(self, session: Session, line: bytes) -> None:
        """Handle one JSON-RPC message."""
        try:
            message = json.loads(line)
        except ValueError:
            self._send(session, {"id": None, "result": None,
                                 "error": [ERR_OTHER, "not valid JSON", None]})
            return
        if not isinstance(message, dict):
            return
        msg_id = message.get("id")
        method = message.get("method")
        msg_params = message.get("params", [])
        if not isinstance(msg_params, list):
            msg_params = []
        try:
            result = self._dispatch(session, method, msg_params)
        except StratumError as err:
            self._reply(session, msg_id, None, [err.code, err.message, None])
            return
        except Exception:
            log.exception("error while handling %s", method)
            self._reply(session, msg_id, None, [ERR_OTHER, "server error", None])
            return
        self._reply(session, msg_id, result, None)
        self._after_reply(session, method)

    def _dispatch(self, session: Session, method: Any, msg_params: list) -> Any:
        """Call the right handler for a method name."""
        if method == "mining.subscribe":
            return self._subscribe(session)
        if method == "mining.authorize":
            return self._authorize(session, msg_params)
        if method == "mining.submit":
            return self._submit(session, msg_params)
        if method == "rig.flags":
            return self._rig_flags(session, msg_params)
        if method == "rig.status":
            return self._rig_status(session, msg_params)
        raise StratumError(ERR_OTHER, f"unknown method: {method}")

    def _after_reply(self, session: Session, method: Any) -> None:
        """Some messages need follow-up messages after the reply."""
        if method == "mining.authorize" and session.authorized:
            self._push_config(session)
            self._send_job(session, clean=True)

    # ---------- Sending ----------

    def _send(self, session: Session, message: dict) -> None:
        line = json.dumps(message, separators=(",", ":")) + "\n"
        try:
            session.writer.write(line.encode("utf-8"))
        except (ConnectionError, RuntimeError):
            pass

    def _reply(self, session: Session, msg_id: Any, result: Any, error: Any) -> None:
        self._send(session, {"id": msg_id, "result": result, "error": error})

    def _notify(self, session: Session, method: str, msg_params: list) -> None:
        """A message from the server that needs no answer (id is null)."""
        self._send(session, {"id": None, "method": method, "params": msg_params})

    # ---------- mining.subscribe ----------

    def _subscribe(self, session: Session) -> list:
        session.subscribed = True
        subscriptions = [["mining.set_difficulty", session.session_id],
                         ["mining.notify", session.session_id]]
        # extranonce2 size is 0: our miners only change the 4-byte nonce.
        return [subscriptions, session.extranonce1, 0]

    # ---------- mining.authorize ----------

    def _authorize(self, session: Session, msg_params: list) -> bool:
        if not session.subscribed:
            raise StratumError(ERR_NOT_SUBSCRIBED, "send mining.subscribe first")
        if len(msg_params) < 1 or not isinstance(msg_params[0], str):
            raise StratumError(ERR_OTHER, "params must be [\"rig.worker\", \"key\"]")
        username = msg_params[0]
        password = msg_params[1] if len(msg_params) > 1 else ""
        if not isinstance(password, str):
            password = ""
        name, _, worker = username.partition(".")
        worker = worker or "default"
        if len(worker) > WORKER_MAX or not worker.isprintable():
            raise StratumError(ERR_OTHER, "worker name is too long or has odd characters")
        if name in self.rigs:
            self._authorize_rig(session, self.rigs[name], password)
        elif self.chain.params.get("allow_personal_miners") and txmod.is_address(name):
            session.payout_to = name
        else:
            log.info("Refused login %r from %s", username, session.peer)
            raise StratumError(ERR_UNAUTHORIZED, "unknown rig or wrong key")
        session.username = username
        session.worker = worker
        log.info("%s logged in from %s", session.name(), session.peer)
        return True

    def _authorize_rig(self, session: Session, rig: Rig, password: str) -> None:
        """Check a rig key. compare_digest takes the same time for any wrong key."""
        # LAB TOGGLE: require_rig_key. False = anyone can log in as any rig.
        if self.chain.params.get("require_rig_key"):
            presented = hash_rig_key(password)
            if not hmac.compare_digest(presented.encode("ascii"), rig.key_hash.encode("ascii")):
                log.info("Wrong key for rig %s from %s", rig.rig_id, session.peer)
                raise StratumError(ERR_UNAUTHORIZED, "unknown rig or wrong key")
        session.rig = rig
        session.payout_to = self.chain.system_addresses["MINE_ESCROW"]

    # ---------- Jobs ----------

    def _is_paused(self, session: Session) -> bool:
        """No work while the whole network or this rig is paused."""
        if self.network_paused:
            return True
        return session.rig is not None and (session.rig.paused or session.rig.health_paused)

    def set_network_paused(self, paused: bool) -> None:
        """Pause or resume the whole network.

        This is a server setting, not a chain param. A governance tx
        could never un-pause a chain that is not making blocks.
        """
        was_paused = self.network_paused
        self.network_paused = paused
        for session in list(self.sessions):
            self._push_config(session)
            if was_paused and not paused and session.authorized:
                self._send_job(session, clean=True)

    def _coinbase_memo(self, session: Session) -> str:
        """Coinbase data: who mined it, plus the extranonce.

        The extranonce makes each miner's coinbase different, so no two
        miners search the same headers.
        """
        if session.rig is not None:
            return f"rig:{session.rig.rig_id} x:{session.extranonce1}"
        return f"solo x:{session.extranonce1}"

    def _block_difficulty(self) -> int:
        """Difficulty of the next block, as a whole number."""
        return max(1, chain.MAX_TARGET // chain.bits_to_target(self.chain.next_bits()))

    def _send_job(self, session: Session, clean: bool) -> None:
        """Build a fresh block template for this miner and send it."""
        if not session.authorized or self._is_paused(session):
            return
        # A share can never be harder than a whole block.
        difficulty = min(session.share_difficulty, self._block_difficulty())
        if difficulty != session.sent_difficulty:
            session.sent_difficulty = difficulty
            self._notify(session, "mining.set_difficulty", [difficulty])
        txs: list[txmod.Transaction] = []
        if self.tx_source is not None:
            txs = self.tx_source()
        template = self.chain.make_template(session.payout_to, txs, int(time.time()),
                                            self._coinbase_memo(session))
        share_target = chain.MAX_TARGET // difficulty
        job = self._store_job(session, template, share_target, clean)
        self._notify(session, "mining.notify", [
            job.job_id,
            template.header.prefix().hex(),
            share_target.to_bytes(32, "big").hex(),
            clean,
        ])

    def _store_job(self, session: Session, template: Block, share_target: int,
                   clean: bool) -> Job:
        """Remember a job so we can check shares for it later."""
        if clean:
            self._forget_jobs(session, list(session.jobs))
        self.job_counter += 1
        job = Job(f"{self.job_counter:x}", template, share_target, session)
        session.jobs[job.job_id] = job
        self.all_jobs[job.job_id] = job
        extra = len(session.jobs) - MAX_JOBS_KEPT
        if extra > 0:
            self._forget_jobs(session, list(session.jobs)[:extra])
        return job

    def _forget_jobs(self, session: Session, job_ids: list[str]) -> None:
        for job_id in job_ids:
            session.jobs.pop(job_id, None)
            self.all_jobs.pop(job_id, None)

    def broadcast_jobs(self, clean: bool) -> None:
        """Send every miner a new job. clean=True means "drop old work now"."""
        for session in list(self.sessions):
            self._push_config(session)
            self._send_job(session, clean)

    async def _refresh_loop(self) -> None:
        """Every job_refresh_seconds: new jobs (fresh timestamps) and vardiff."""
        last = time.time()
        while True:
            await asyncio.sleep(1)
            try:
                last = self._refresh_tick(last)
            except Exception:
                log.exception("job refresh failed (will try again)")

    def _refresh_tick(self, last: float) -> float:
        """One tick of the refresh timer. Returns the time of the last full refresh."""
        now = time.time()
        for session in list(self.sessions):
            if self._vardiff(session, now):
                self._send_job(session, clean=False)
        if now - last >= self.chain.params.get("job_refresh_seconds"):
            self.broadcast_jobs(clean=False)
            return now
        return last

    # ---------- Vardiff ----------

    def _vardiff(self, session: Session, now: float) -> bool:
        """Adjust share difficulty so each miner sends about one share every 10 s.

        Returns True if the difficulty changed.
        """
        elapsed = now - session.vardiff_start
        shares = session.vardiff_shares
        if shares < VARDIFF_MAX_SHARES and elapsed < VARDIFF_WINDOW_SECONDS:
            return False
        old = session.share_difficulty
        wanted_seconds = self.chain.params.get("share_target_seconds")
        if shares == 0:
            new = old // VARDIFF_MAX_CHANGE
        else:
            # Floats are fine here: vardiff is not a chain rule.
            new = int(old * shares * wanted_seconds / max(elapsed, 0.001))
        new = max(old // VARDIFF_MAX_CHANGE, min(old * VARDIFF_MAX_CHANGE, new))
        new = max(1, min(new, self._block_difficulty()))
        session.vardiff_start = now
        session.vardiff_shares = 0
        if new == old:
            return False
        session.share_difficulty = new
        return True

    # ---------- mining.submit ----------

    def _find_job(self, session: Session, worker: str, job_id: str) -> Job:
        """Find the job a share belongs to."""
        # LAB TOGGLE: bind_shares_to_session. False = a share copied from
        # another miner's job is accepted here (share stealing).
        if self.chain.params.get("bind_shares_to_session"):
            if worker != session.username:
                raise StratumError(ERR_UNAUTHORIZED, "worker is not logged in on this connection")
            job = session.jobs.get(job_id)
        else:
            job = self.all_jobs.get(job_id)
        if job is None:
            raise StratumError(ERR_JOB_NOT_FOUND, "job not found (stale)")
        return job

    def _submit(self, session: Session, msg_params: list) -> bool:
        if not session.authorized:
            raise StratumError(ERR_UNAUTHORIZED, "log in first")
        if len(msg_params) < 3 or not all(isinstance(p, str) for p in msg_params[:3]):
            raise StratumError(ERR_OTHER, "params must be [worker, job_id, nonce_hex]")
        worker, job_id, nonce_hex = msg_params[0], msg_params[1], msg_params[2].lower()
        if self._is_paused(session):
            raise StratumError(ERR_OTHER, "mining is paused")
        job = self._find_job(session, worker, job_id)
        if not txmod.is_hex(nonce_hex, 8):
            raise StratumError(ERR_OTHER, "nonce must be 8 hex characters")
        nonce = int(nonce_hex, 16)
        if nonce in job.seen_nonces:
            session.shares_bad += 1
            raise StratumError(ERR_DUPLICATE, "duplicate share")
        job.seen_nonces.add(nonce)
        header = job.block.header.with_nonce(nonce)
        if int.from_bytes(header.hash(), "big") > job.share_target:
            session.shares_bad += 1
            raise StratumError(ERR_LOW_DIFFICULTY, "share is above the target (low difficulty)")
        session.shares_ok += 1
        session.vardiff_shares += 1
        if chain.hash_meets_target(header.hash(), header.bits):
            self._found_block(session, Block(header, job.block.txs))
        return True

    def _found_block(self, session: Session, block: Block) -> None:
        """A share good enough to be a whole block!"""
        if block.header.prev_hash.hex() != self.chain.tip.hash:
            log.info("%s found a block on an old tip. Too late, someone was faster.",
                     session.name())
            return
        try:
            how = self.chain.add_block(block)
        except BlockError as err:
            log.warning("%s sent a block we refused: %s", session.name(), err)
            return
        entry = self.chain.get(block.hash_hex())
        assert entry is not None
        self.db.save_block(block, entry.height)
        session.blocks += 1
        if self.on_block is not None:
            self.on_block(block, how, session)
        if how != chain.SIDE:
            self.broadcast_jobs(clean=True)

    # ---------- rig.flags and rig.status ----------

    def _rig_flags(self, session: Session, msg_params: list) -> bool:
        """Save the latest flag list and hand it to the game, which judges it."""
        if session.rig is None:
            raise StratumError(ERR_UNAUTHORIZED, "only rigs report flags")
        if len(msg_params) < 1 or not isinstance(msg_params[0], list):
            raise StratumError(ERR_OTHER, "params must be [[{name, token}, ...]]")
        flags = []
        for item in msg_params[0][:MAX_FLAGS_REPORTED]:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            token = item.get("token")
            if not isinstance(name, str) or not isinstance(token, str):
                continue
            flags.append({"name": name[:FLAG_NAME_MAX], "token": token[:FLAG_TOKEN_MAX]})
        session.flags = flags
        self.db.save_rig_flags(session.rig.rig_id, flags)
        if self.on_flags is not None:
            self.on_flags(session.rig.rig_id, flags)   # the game judges them
        return True

    def _rig_status(self, session: Session, msg_params: list) -> bool:
        """Save the latest health report (model, temperature, speed...)."""
        if session.rig is None:
            raise StratumError(ERR_UNAUTHORIZED, "only rigs report status")
        if len(msg_params) < 1 or not isinstance(msg_params[0], dict):
            raise StratumError(ERR_OTHER, "params must be [{model, temp_c, ...}]")
        status = clean_status(msg_params[0])
        session.status = status
        self.db.save_rig_status(session.rig.rig_id, status)
        return True

    # ---------- rig.config ----------

    def rig_config(self, session: Session) -> dict:
        """Settings this miner should use right now."""
        p = self.chain.params
        config = {
            "workers": 0,  # 0 = all cores
            "paused": self._is_paused(session),
            "temp_pause_c": p.get("temp_pause_c"),
            "temp_resume_c": p.get("temp_resume_c"),
        }
        rig = session.rig
        if rig is None:
            return config
        if rig.workers is not None:
            config["workers"] = rig.workers
        elif rig.rig_class == "city":
            config["workers"] = 1
        if rig.temp_pause_c is not None:
            config["temp_pause_c"] = rig.temp_pause_c
        if rig.temp_resume_c is not None:
            config["temp_resume_c"] = rig.temp_resume_c
        return config

    def _push_config(self, session: Session) -> None:
        """Send rig.config, but only if it changed."""
        if not session.authorized:
            return
        config = self.rig_config(session)
        if config != session.last_config:
            session.last_config = config
            self._notify(session, "rig.config", [config])

    def kick(self, rig_id: str = "", ip: str = "") -> int:
        """Disconnect every session of a rig, or from an IP. Returns how many."""
        count = 0
        for session in list(self.sessions):
            same_rig = rig_id != "" and session.rig is not None and session.rig.rig_id == rig_id
            same_ip = ip != "" and session.peer == ip
            if same_rig or same_ip:
                session.writer.close()
                count += 1
        return count

    def replace_chain(self, new_chain: Chain) -> None:
        """After a reset or restore: forget all old work and send fresh jobs."""
        self.chain = new_chain
        self.all_jobs.clear()
        for session in list(self.sessions):
            session.jobs.clear()
            if session.rig is not None:
                session.payout_to = new_chain.system_addresses["MINE_ESCROW"]
            elif session.authorized and not new_chain.params.get("allow_personal_miners"):
                session.writer.close()   # personal mining is off by default on a new chain
        self.broadcast_jobs(clean=True)

    def set_rigs(self, rigs: dict[str, Rig]) -> None:
        """Use a new rig list (after rigs.toml is reloaded)."""
        self.rigs = rigs
        for session in list(self.sessions):
            if session.rig is None:
                continue
            new = rigs.get(session.rig.rig_id)
            if new is None or new.key_hash != session.rig.key_hash:
                log.info("%s was removed or got a new key. Disconnecting.", session.name())
                session.writer.close()
                continue
            was_paused = self._is_paused(session)
            session.rig = new
            self._push_config(session)
            if was_paused and not self._is_paused(session):
                self._send_job(session, clean=True)


STATUS_FIELDS = ("model", "os_bits", "python", "cores", "workers", "temp_c",
                 "paused_reason", "khs")


def clean_status(data: dict) -> dict:
    """Keep only the status fields we know, with simple values."""
    status: dict = {}
    for name in STATUS_FIELDS:
        value = data.get(name)
        if isinstance(value, str):
            status[name] = value[:STATUS_TEXT_MAX]
        elif isinstance(value, (int, float)) or value is None:
            status[name] = value
    return status
