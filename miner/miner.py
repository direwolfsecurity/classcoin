#!/usr/bin/env python3
"""ClassCoin miner for Raspberry Pi.

ONE file. Standard library ONLY. Works on Python 3.9 and newer,
32-bit or 64-bit, Pi 3 / Pi 4 / Pi 5 / Zero 2 W.

Usage:
  python3 miner.py --pool SERVER:3333 --rig pi03 --key RIGKEY

The rig key can also come from the CLASSCOIN_RIG_KEY environment
variable, so it does not show up in `ps`.

Being a good guest on a Cyber City Pi:
  - The miner runs at the lowest priority (nice 19).
  - It pauses when the Pi gets hot.
  - The server can pause it or change how many cores it uses, any time.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import queue
import signal
import socket
import struct
import sys
import time

VERSION = "classcoin-miner/1.0"
DEFAULT_FLAGS_DIR = "/opt/classcoin/flags"
THERMAL_FILE = "/sys/class/thermal/thermal_zone0/temp"
MODEL_FILE = "/proc/device-tree/model"

STATUS_LINE_SECONDS = 5     # print the status line this often
REPORT_SECONDS = 30         # send rig.flags and rig.status this often
TEMP_CHECK_SECONDS = 2      # read the temperature this often
CHECK_EVERY = 4096          # workers look for a new job after this many nonces
MAX_FLAG_FILES = 64
MAX_TOKEN_BYTES = 128
MAX_LINE_BYTES = 1_000_000
MAX_RESULTS_PER_LOOP = 2000  # shares handled before we check the server again
MAX_BACKOFF_SECONDS = 60
NONCE_SPACE = 2**32         # the nonce is 4 bytes, so 4,294,967,296 tries per job


# ====================================================================
# Hashing (this runs in the worker processes)
# ====================================================================

def block_hash(prefix: bytes, nonce: int) -> bytes:
    """Full header hash: sha256(sha256(76-byte prefix + 4-byte nonce))."""
    header = prefix + struct.pack(">I", nonce)
    return hashlib.sha256(hashlib.sha256(header).digest()).digest()


def scan_nonces(prefix: bytes, target: bytes, start: int, end: int) -> list:
    """Try every nonce from start to end-1. Return (nonce, hash) for each one
    that beats the target.

    MIDSTATE TRICK (real miners optimize like this):
    SHA-256 eats data in 64-byte blocks. The first 64 bytes of the header
    are the same for every nonce. So we hash them ONCE, then copy that
    half-done hash for each nonce and add only the last 16 bytes.
    That skips about a quarter of the work.
    """
    first_64 = hashlib.sha256(prefix[:64])   # the "midstate"
    last_12 = prefix[64:]                    # the end of the prefix (before the nonce)
    sha256 = hashlib.sha256
    pack = struct.pack
    found = []
    for nonce in range(start, end):
        inner = first_64.copy()
        inner.update(last_12 + pack(">I", nonce))
        digest = sha256(inner.digest()).digest()
        # Both are 32 bytes, big-endian, so comparing bytes compares the numbers.
        if digest <= target:
            found.append((nonce, digest))
    return found


def nonce_slice(index: int, count: int) -> tuple:
    """Worker `index` of `count` scans its own part of the nonce space."""
    size = NONCE_SPACE // count
    start = index * size
    end = NONCE_SPACE if index == count - 1 else start + size
    return start, end


def worker_main(index: int, count: int, jobs, results, generation, paused, stop,
                hash_counts, parent_pid: int) -> None:
    """One worker process. Gets jobs from `jobs`, puts shares in `results`."""
    try:
        worker_loop(index, count, jobs, results, generation, paused, stop,
                    hash_counts, parent_pid)
    except KeyboardInterrupt:
        pass


def should_quit(stop, parent_pid: int) -> bool:
    """Quit if told to, or if the main process died (we would be an orphan)."""
    return stop.value == 1 or os.getppid() != parent_pid


def newest_job(jobs, current):
    """Take the newest job from the queue. Keep `current` if nothing new."""
    while True:
        try:
            current = jobs.get_nowait()
        except queue.Empty:
            return current


def worker_loop(index: int, count: int, jobs, results, generation, paused, stop,
                hash_counts, parent_pid: int) -> None:
    job = None
    next_nonce = 0
    finished = False   # we scanned our whole slice of this job
    while not should_quit(stop, parent_pid):
        newer = newest_job(jobs, None)
        if newer is not None:
            job = newer
            next_nonce = nonce_slice(index, count)[0]
            finished = False
        if job is None or finished or paused.value == 1:
            time.sleep(0.2)
            continue
        if job[4] != generation.value:
            # A newer job is on its way. Never redo an old one.
            time.sleep(0.01)
            continue
        next_nonce, finished = mine_job(job, next_nonce, index, count, results,
                                        generation, paused, stop, hash_counts, parent_pid)


def mine_job(job, nonce: int, index: int, count: int, results, generation, paused, stop,
             hash_counts, parent_pid: int) -> tuple:
    """Scan this worker's slice of one job, starting at `nonce`.

    Returns (next nonce to try, True if the job is done). After a pause
    we carry on from where we stopped, so no share is sent twice.
    """
    job_id, prefix, target, block_target, job_generation = job
    end = nonce_slice(index, count)[1]
    while nonce < end:
        chunk_end = min(nonce + CHECK_EVERY, end)
        for found, digest in scan_nonces(prefix, target, nonce, chunk_end):
            results.put((job_id, found))
            if digest <= block_target:
                # A whole block! Any more work on this job is wasted,
                # because the server will move on to the next block.
                hash_counts[index] += found + 1 - nonce
                return found + 1, True
        hash_counts[index] += chunk_end - nonce
        nonce = chunk_end
        # Stop right away if there is a newer job, a pause, or a quit.
        if generation.value != job_generation or paused.value == 1:
            return nonce, False
        if should_quit(stop, parent_pid):
            return nonce, False
    return nonce, True


# ====================================================================
# Reading the Pi
# ====================================================================

def read_temp_c():
    """CPU temperature in Celsius, or None if this computer has no sensor."""
    try:
        with open(THERMAL_FILE) as f:
            return int(f.read().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def read_model() -> str:
    """Like 'Raspberry Pi 4 Model B Rev 1.4'."""
    try:
        with open(MODEL_FILE, "rb") as f:
            return f.read().replace(b"\x00", b"").decode("utf-8", "replace").strip()
    except OSError:
        return "unknown"


def read_one_flag(path: str):
    """Read one flag file safely. Returns the token text, or None to skip it.

    O_NOFOLLOW: we refuse symlinks. Otherwise a student could link a
    "flag" to a secret file and make the miner send it to the server.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (info.st_mode & 0o170000) != 0o100000:   # only regular files
            return None
        data = os.read(fd, MAX_TOKEN_BYTES)
    except OSError:
        return None
    finally:
        os.close(fd)
    return data.decode("utf-8", "replace").strip()


def read_flags(folder: str) -> list:
    """Every flag file: the file name is the player alias, the content is the token.

    The miner does not judge flags. The server does.
    """
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    flags = []
    for name in names:
        if name.startswith(".") or len(flags) >= MAX_FLAG_FILES:
            continue
        token = read_one_flag(os.path.join(folder, name))
        if token is not None:
            flags.append({"name": name, "token": token})
    return flags


# ====================================================================
# The main process: talks to the pool and runs the workers
# ====================================================================

class LoginRefused(Exception):
    """The pool said no to our rig id or key."""


class Miner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.host, self.port = parse_pool(args.pool)
        self.username = args.rig + "." + args.worker
        self.key = args.key
        self.flags_dir = args.flags_dir
        self.rig = args.rig
        self.status_file = args.status_file
        self.ctx = multiprocessing.get_context("fork")
        self.cores = os.cpu_count() or 1
        if args.workers is not None:
            self.wanted_workers = args.workers
        elif args.rig_class == "city":
            self.wanted_workers = 1
        else:
            self.wanted_workers = 0   # 0 = all cores
        # Values shared with the workers (no locks: one writer each).
        self.generation = self.ctx.RawValue("i", 0)
        self.paused = self.ctx.RawValue("i", 1)
        self.results = self.ctx.Queue()
        self.pool = []          # list of (process, job queue)
        self.pool_stop = None
        self.hash_counts = None
        # Pause reasons: "server", "hot", "offline". Empty = mining.
        self.pause_reasons = {"offline"}
        self.temp_pause_c = 75
        self.temp_resume_c = 68
        self.temp_c = None
        # Jobs and shares.
        self.link = "connecting"    # for the small screen: connecting, ok, no_name, no_answer, refused
        self.sock = None
        self.buffer = b""
        self.jobs = {}          # job_id -> (prefix, block_target)
        self.live_job_ids = set()
        self.current_job = None
        self.next_id = 100
        self.pending = {}       # message id -> True if that share is a whole block
        self.shares_ok = 0
        self.shares_bad = 0
        self.blocks = 0
        self.share_difficulty = 0
        self.flag_names = []
        # Timers and speed.
        self.last_status = 0.0
        self.last_report = 0.0
        self.last_temp = 0.0
        self.speed_hs = 0.0
        self.speed_mark = (time.monotonic(), 0.0)

    # ---------- Workers ----------

    def worker_count(self) -> int:
        if self.wanted_workers <= 0:
            return self.cores
        return min(self.wanted_workers, self.cores)

    def start_workers(self) -> None:
        """Start one process per worker. Each gets its own job queue."""
        count = self.worker_count()
        self.pool_stop = self.ctx.RawValue("i", 0)
        self.hash_counts = self.ctx.RawArray("d", count)
        self.speed_mark = (time.monotonic(), 0.0)
        self.pool = []
        for index in range(count):
            jobs = self.ctx.Queue()
            process = self.ctx.Process(
                target=worker_main, daemon=True,
                args=(index, count, jobs, self.results, self.generation, self.paused,
                      self.pool_stop, self.hash_counts, os.getpid()))
            process.start()
            self.pool.append((process, jobs))
        if self.current_job is not None:
            self.send_job_to_workers()

    def stop_workers(self) -> None:
        if self.pool_stop is not None:
            self.pool_stop.value = 1
        for process, jobs in self.pool:
            jobs.cancel_join_thread()   # do not hang on jobs nobody will read
            process.join(timeout=2)
            if process.is_alive():
                process.terminate()
        self.pool = []

    def set_worker_count(self, wanted: int) -> None:
        """The server asked for a different number of workers. No restart needed."""
        if wanted == self.wanted_workers:
            return
        self.wanted_workers = wanted
        self.stop_workers()
        self.start_workers()
        self.last_report = 0.0  # tell the server soon
        say(f"Now using {self.worker_count()} worker(s).")

    def send_job_to_workers(self) -> None:
        """Give every worker the current job. A new generation stops old work at once."""
        self.generation.value += 1
        job_id, prefix, share_target = self.current_job
        block_target = self.jobs[job_id][1]
        job = (job_id, prefix, share_target, block_target, self.generation.value)
        for _process, jobs in self.pool:
            jobs.put(job)

    def update_pause(self) -> None:
        self.paused.value = 1 if self.pause_reasons else 0

    def pause(self, reason: str, on: bool) -> None:
        if on:
            self.pause_reasons.add(reason)
        else:
            self.pause_reasons.discard(reason)
        self.update_pause()

    # ---------- Talking to the pool ----------

    def send(self, message: dict) -> None:
        line = json.dumps(message, separators=(",", ":")) + "\n"
        self.sock.sendall(line.encode("utf-8"))

    def connect(self) -> None:
        say(f"Connecting to {self.host}:{self.port} ...")
        self.write_status_file()    # connecting can take a while: tell the screen first
        self.sock = socket.create_connection((self.host, self.port), timeout=10)
        self.sock.settimeout(0.2)
        self.buffer = b""
        self.send({"id": 1, "method": "mining.subscribe", "params": [VERSION]})
        self.send({"id": 2, "method": "mining.authorize", "params": [self.username, self.key]})

    def disconnect(self) -> None:
        self.pause("offline", True)
        self.current_job = None
        self.jobs = {}
        self.live_job_ids = set()
        self.pending = {}
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def read_lines(self) -> list:
        """Read whatever the server sent. Returns complete lines."""
        try:
            data = self.sock.recv(65536)
        except socket.timeout:
            return []
        if not data:
            raise ConnectionError("the server closed the connection")
        self.buffer += data
        if len(self.buffer) > MAX_LINE_BYTES:
            raise ConnectionError("the server sent a line that is too long")
        lines = self.buffer.split(b"\n")
        self.buffer = lines.pop()
        return lines

    def handle_line(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        method = message.get("method")
        if method is not None:
            self.handle_notification(method, message.get("params") or [])
        else:
            self.handle_response(message)

    def handle_notification(self, method: str, params: list) -> None:
        if method == "mining.notify" and len(params) >= 4:
            self.new_job(params)
        elif method == "mining.set_difficulty" and params:
            self.share_difficulty = params[0]
        elif method == "rig.config" and params and isinstance(params[0], dict):
            self.apply_config(params[0])

    def handle_response(self, message: dict) -> None:
        msg_id = message.get("id")
        ok = message.get("result") is True
        error = message.get("error")
        if msg_id == 2:
            if message.get("result") is not True:
                raise LoginRefused(error_text(error))
            say(f"Logged in as {self.username}.")
            self.link = "ok"
            self.pause("offline", False)
            self.last_report = 0.0  # send flags and status right away
        elif msg_id in self.pending:
            is_block = self.pending.pop(msg_id)
            if ok:
                self.shares_ok += 1
                if is_block:
                    self.blocks += 1
                    say("*** BLOCK FOUND! ***")
            else:
                self.shares_bad += 1
                say(f"Share rejected: {error_text(error)}")

    def new_job(self, params: list) -> None:
        job_id, prefix_hex, target_hex, clean = params[0], params[1], params[2], params[3]
        try:
            prefix = bytes.fromhex(prefix_hex)
            share_target = bytes.fromhex(target_hex)
        except (TypeError, ValueError):
            return
        if len(prefix) != 76 or len(share_target) != 32:
            return
        # bits sit at bytes 72-75 of the header. We can work out the
        # block target ourselves and know when a share is a whole block.
        bits = struct.unpack(">I", prefix[72:76])[0]
        self.jobs[job_id] = (prefix, bits_to_target_bytes(bits))
        if clean:
            self.live_job_ids = set()
        self.live_job_ids.add(job_id)
        for old_id in list(self.jobs):
            if old_id not in self.live_job_ids:
                del self.jobs[old_id]
        self.current_job = (job_id, prefix, share_target)
        self.send_job_to_workers()

    def apply_config(self, config: dict) -> None:
        """rig.config from the server. Applied right away, no restart."""
        pause_c = config.get("temp_pause_c")
        resume_c = config.get("temp_resume_c")
        if isinstance(pause_c, int) and isinstance(resume_c, int) and resume_c < pause_c:
            self.temp_pause_c = pause_c
            self.temp_resume_c = resume_c
        paused = config.get("paused") is True
        if paused != ("server" in self.pause_reasons):
            say("Server says: PAUSE." if paused else "Server says: mine.")
        self.pause("server", paused)
        workers = config.get("workers")
        if isinstance(workers, int) and workers >= 0:
            self.set_worker_count(workers)

    def submit_results(self) -> None:
        """Send the shares the workers found.

        We stop after MAX_RESULTS_PER_LOOP, so we always get back to
        reading the server (a new job must never wait behind old shares).
        """
        for _ in range(MAX_RESULTS_PER_LOOP):
            try:
                job_id, nonce = self.results.get_nowait()
            except queue.Empty:
                return
            if job_id not in self.live_job_ids or job_id not in self.jobs:
                continue   # old work, or a job that already made a block. Drop it.
            prefix, block_target = self.jobs[job_id]
            is_block = block_hash(prefix, nonce) <= block_target
            self.pending[self.next_id] = is_block
            self.send({"id": self.next_id, "method": "mining.submit",
                       "params": [self.username, job_id, "%08x" % nonce]})
            self.next_id += 1
            if is_block:
                # This job just made a block. More shares on it are useless:
                # the server is about to send a new job.
                self.live_job_ids.discard(job_id)

    def send_reports(self) -> None:
        """rig.flags and rig.status, every 30 seconds."""
        flags = read_flags(self.flags_dir)
        self.flag_names = [f["name"] for f in flags]
        self.send({"id": None, "method": "rig.flags", "params": [flags]})
        status = {
            "model": read_model(),
            "os_bits": struct.calcsize("P") * 8,
            "python": "%d.%d.%d" % sys.version_info[:3],
            "cores": self.cores,
            "workers": len(self.pool),
            "temp_c": self.temp_c,
            "paused_reason": ",".join(sorted(self.pause_reasons)),
            "khs": round(self.speed_hs / 1000.0, 1),
        }
        self.send({"id": None, "method": "rig.status", "params": [status]})

    # ---------- Timers ----------

    def check_temp(self) -> None:
        """Thermal throttle. Never let the Pi reach its own 80 C throttle."""
        self.temp_c = read_temp_c()
        if self.temp_c is None:
            return
        hot = "hot" in self.pause_reasons
        if not hot and self.temp_c >= self.temp_pause_c:
            say(f"Too hot ({self.temp_c:.0f} C). Pausing until below {self.temp_resume_c} C.")
            self.pause("hot", True)
        elif hot and self.temp_c < self.temp_resume_c:
            say(f"Cooled down ({self.temp_c:.0f} C). Mining again.")
            self.pause("hot", False)

    def measure_speed(self) -> None:
        now = time.monotonic()
        total = sum(self.hash_counts) if self.hash_counts is not None else 0.0
        then, then_total = self.speed_mark
        if now - then >= 1:
            self.speed_hs = max(0.0, total - then_total) / (now - then)
            self.speed_mark = (now, total)

    def status_line(self) -> str:
        flags = ", ".join(self.flag_names) or "none"
        line = (f"Speed: {self.speed_hs / 1000:.0f} kH/s | "
                f"Shares: {self.shares_ok} ok, {self.shares_bad} bad | "
                f"Blocks: {self.blocks} | Flags: {flags}")
        if self.temp_c is not None:
            line += f" | Temp: {self.temp_c:.0f} C"
        if self.pause_reasons:
            line += " | PAUSED: " + ", ".join(sorted(self.pause_reasons))
        return line

    def write_status_file(self) -> None:
        """The same numbers for screen.py, if this Pi has a small screen. No secrets here.

        We write a new file and rename it, so nobody ever reads half a file.
        """
        if not self.status_file:
            return
        status = {
            "time": time.time(),
            "rig": self.rig,
            "server": f"{self.host}:{self.port}",
            "link": self.link,
            "khs": round(self.speed_hs / 1000.0, 1),
            "shares_ok": self.shares_ok,
            "shares_bad": self.shares_bad,
            "blocks": self.blocks,
            "flags": self.flag_names,
            "temp_c": self.temp_c,
            "paused": sorted(self.pause_reasons),
        }
        try:
            with open(self.status_file + ".new", "w", encoding="utf-8") as f:
                json.dump(status, f)
            os.replace(self.status_file + ".new", self.status_file)
        except OSError:
            pass    # the screen is only an extra: mining goes on

    def timers(self, connected: bool) -> None:
        now = time.monotonic()
        if now - self.last_temp >= TEMP_CHECK_SECONDS:
            self.last_temp = now
            self.check_temp()
        if now - self.last_status >= STATUS_LINE_SECONDS:
            self.last_status = now
            self.measure_speed()
            say(self.status_line())
            self.write_status_file()
        if connected and "offline" not in self.pause_reasons \
                and now - self.last_report >= REPORT_SECONDS:
            self.last_report = now
            self.send_reports()

    # ---------- Main loops ----------

    def session(self) -> None:
        """Talk to the pool until the connection breaks."""
        self.connect()
        while True:
            for line in self.read_lines():
                self.handle_line(line)
            self.submit_results()
            self.timers(connected=True)

    def wait(self, seconds: float) -> None:
        """Sleep, but keep the status line and temperature checks going."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(0.2)
            self.timers(connected=False)

    def run(self) -> None:
        self.start_workers()
        backoff = 1
        while True:
            started = time.monotonic()
            try:
                self.session()
            except LoginRefused as err:
                say(f"Login refused: {err}. Check --rig and --key.")
                self.link = "refused"
                backoff = MAX_BACKOFF_SECONDS
            except socket.gaierror as err:
                say(f"Nobody knows the name {self.host}: {err}")
                self.link = "no_name"
            except (OSError, ConnectionError) as err:
                say(f"Connection problem: {err}")
                self.link = "no_answer"
            self.disconnect()
            if time.monotonic() - started > 60:
                backoff = 1   # we were connected for a while, so retry fast
            say(f"Trying again in {backoff} s.")
            self.wait(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)


# ====================================================================
# Small helpers
# ====================================================================

def bits_to_target_bytes(bits: int) -> bytes:
    """Compact bits -> 32-byte target (same math as the server's chain.py)."""
    size = bits >> 24
    mantissa = bits & 0x007FFFFF
    if size <= 3:
        target = mantissa >> (8 * (3 - size))
    else:
        target = mantissa << (8 * (size - 3))
    target = min(target, 2**256 - 1)
    return target.to_bytes(32, "big")


def error_text(error) -> str:
    """Stratum errors look like [23, "low difficulty", null]."""
    if isinstance(error, list) and len(error) >= 2:
        return str(error[1])
    if error is None:
        return "no reason given"
    return str(error)


def parse_pool(text: str) -> tuple:
    host, _, port = text.rpartition(":")
    if not host or not port.isdigit():
        raise SystemExit("--pool must look like SERVER:3333")
    return host, int(port)


def say(text: str) -> None:
    print(time.strftime("%H:%M:%S") + " " + text, flush=True)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClassCoin Pi miner")
    parser.add_argument("--pool", required=True, help="SERVER:PORT, like 10.0.0.5:3333")
    parser.add_argument("--rig", required=True, help="rig id, like pi03")
    parser.add_argument("--key", default=os.environ.get("CLASSCOIN_RIG_KEY", ""),
                        help="rig key (or set CLASSCOIN_RIG_KEY)")
    parser.add_argument("--worker", default=socket.gethostname()[:32] or "main",
                        help="worker name (default: this computer's name)")
    parser.add_argument("--rig-class", choices=("dedicated", "city"), default="dedicated",
                        help="dedicated = all cores, city = 1 core (until the server says)")
    parser.add_argument("--workers", type=int, default=None,
                        help="start with this many workers (the server can change it)")
    parser.add_argument("--flags-dir", default=DEFAULT_FLAGS_DIR, help="flag files folder")
    parser.add_argument("--status-file", default="",
                        help="also write the status here, for screen.py")
    return parser.parse_args(argv)


def on_sigterm(signum, frame) -> None:
    raise SystemExit(0)


def main() -> None:
    args = parse_args()
    try:
        os.nice(19)   # lowest priority: the Pi's real job always comes first
    except OSError:
        pass
    signal.signal(signal.SIGTERM, on_sigterm)
    miner = Miner(args)
    say(f"{VERSION} on {read_model()}, Python {sys.version.split()[0]}, "
        f"{miner.cores} cores, using {miner.worker_count()}.")
    try:
        miner.run()
    except (KeyboardInterrupt, SystemExit):
        say("Stopping.")
    finally:
        miner.stop_workers()


if __name__ == "__main__":
    main()
