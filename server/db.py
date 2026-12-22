"""SQLite storage: blocks, rig reports, and the instructor's settings.

The database stores BLOCKS, not balances. On startup we replay every
block to rebuild the balances (see load_chain). The blocks are the truth.

WAL mode lets the web pages read while the node writes.
Only classcoind writes to this file, so there is never a writer fight.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import chain
from chain import Block, Chain

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
    hash        TEXT PRIMARY KEY,
    height      INTEGER NOT NULL,
    prev_hash   TEXT NOT NULL,
    data        TEXT NOT NULL,      -- the whole block as JSON
    received_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS blocks_height ON blocks (height);
CREATE TABLE IF NOT EXISTS rig_reports (
    rig_id       TEXT PRIMARY KEY,
    flags        TEXT NOT NULL DEFAULT '[]',   -- latest rig.flags list (JSON)
    status       TEXT NOT NULL DEFAULT '{}',   -- latest rig.status object (JSON)
    flags_at     INTEGER NOT NULL DEFAULT 0,
    status_at    INTEGER NOT NULL DEFAULT 0
);

-- ---- Instructor settings. These SURVIVE a reset. ----
CREATE TABLE IF NOT EXISTS rigs (
    rig_id        TEXT PRIMARY KEY,
    key_hash      TEXT NOT NULL,      -- sha256 of the rig key. The key itself is shown once.
    rig_class     TEXT NOT NULL,      -- "dedicated" or "city"
    city_system   TEXT NOT NULL DEFAULT '',
    workers       INTEGER,            -- NULL = default for the class
    paused        INTEGER NOT NULL DEFAULT 0,
    temp_pause_c  INTEGER,            -- NULL = use the live param
    temp_resume_c INTEGER,
    max_flags     INTEGER,            -- NULL = use the live param (game, Phase 6)
    payout_pct    INTEGER NOT NULL DEFAULT 100,  -- payout multiplier in percent (game)
    blackout      INTEGER NOT NULL DEFAULT 0,    -- 1 = this rig pays nothing (game)
    created_at    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS players (
    alias       TEXT PRIMARY KEY,     -- the ONLY name shown in public
    first_name  TEXT NOT NULL,        -- real names: admin pages only
    last_name   TEXT NOT NULL,
    address     TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS stratum_bans (
    ip      TEXT PRIMARY KEY,
    reason  TEXT NOT NULL DEFAULT '',
    at      INTEGER NOT NULL
);
-- Limited tokens for other programs (ForgeRange, the service checker). Hashes only.
CREATE TABLE IF NOT EXISTS api_tokens (
    name        TEXT PRIMARY KEY,
    token_hash  TEXT NOT NULL UNIQUE,
    scopes      TEXT NOT NULL,        -- like "players,read"
    created_at  INTEGER NOT NULL
);
-- One-time codes that turn a Pi into a rig. Hashes only.
CREATE TABLE IF NOT EXISTS join_codes (
    code_hash   TEXT PRIMARY KEY,
    rig_id      TEXT NOT NULL UNIQUE, -- a new code for a rig replaces the old one
    rig_class   TEXT NOT NULL,
    city_system TEXT NOT NULL DEFAULT '',
    expires_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_log (
    id      INTEGER PRIMARY KEY,
    at      INTEGER NOT NULL,
    who     TEXT NOT NULL,           -- "web" or "coinctl"
    ip      TEXT NOT NULL,
    action  TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS hall_of_fame (
    id          INTEGER PRIMARY KEY,
    season      TEXT NOT NULL,
    chain_id    TEXT NOT NULL,
    category    TEXT NOT NULL,
    alias       TEXT NOT NULL,
    value       TEXT NOT NULL,
    recorded_at INTEGER NOT NULL
);

-- ---- Wiped by a reset. ----
-- Game tables. Coin BALANCES never live here (they are on the chain).
-- A collector is an IOU: coins the game owes a player, held in MINE_ESCROW.
CREATE TABLE IF NOT EXISTS player_state (
    alias           TEXT PRIMARY KEY,
    collector       INTEGER NOT NULL DEFAULT 0,  -- base units owed, waiting to be collected
    vault_level     INTEGER NOT NULL DEFAULT 1,
    last_collect_at INTEGER NOT NULL DEFAULT 0,
    shield_until    INTEGER NOT NULL DEFAULT 0,
    joined_at       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rig_flags (
    rig_id  TEXT NOT NULL,
    alias   TEXT NOT NULL,
    since   INTEGER NOT NULL,       -- when the SERVER first saw this flag (file times are ignored)
    PRIMARY KEY (rig_id, alias)
);
CREATE TABLE IF NOT EXISTS game_events (
    id      INTEGER PRIMARY KEY,
    at      INTEGER NOT NULL,
    kind    TEXT NOT NULL,          -- takeover, flag, payout, collect, unclaimed, ...
    rig_id  TEXT NOT NULL DEFAULT '',
    alias   TEXT NOT NULL DEFAULT '',
    other   TEXT NOT NULL DEFAULT '',
    amount  INTEGER NOT NULL DEFAULT 0,
    detail  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS game_events_kind ON game_events (kind, id);
CREATE TABLE IF NOT EXISTS scheduled_changes (
    id         INTEGER PRIMARY KEY,
    note       TEXT NOT NULL DEFAULT '',   -- like "GOLD RUSH"
    changes    TEXT NOT NULL,              -- JSON of params to set at start_at
    revert     TEXT,                       -- JSON of the old values, saved at start
    start_at   INTEGER NOT NULL,
    end_at     INTEGER,                    -- NULL = never change back
    status     TEXT NOT NULL,              -- waiting, active, done, cancelled, failed
    message    TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
"""

# Tables a reset empties. Everything else (rigs, players, log, hall of fame) stays.
RESET_TABLES = ("blocks", "rig_reports", "scheduled_changes", "player_state", "rig_flags",
                "game_events")
# Meta keys a reset forgets (game counters that belong to one chain).
RESET_META = ("chain_id", "game_owed_to_bank", "game_last_height")

# Columns added after a table was first made. Old databases get them on start.
ADDED_COLUMNS = (
    ("players", "password_hash", "TEXT NOT NULL DEFAULT ''"),
    ("players", "crew_tag", "TEXT NOT NULL DEFAULT ''"),
    # Raid cap: a lost flag that still earns until this time (0 = a normal flag).
    ("rig_flags", "drop_after", "INTEGER NOT NULL DEFAULT 0"),
    # Paused by a service check (not by the instructor). The two never undo each other.
    ("rigs", "health_paused", "INTEGER NOT NULL DEFAULT 0"),
)


class Database:
    """A small wrapper around one SQLite file."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # classcoind uses this from ONE thread (its event loop). Tests run the web app
        # in a helper thread, so we turn off SQLite's same-thread check.
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.upgrade()

    def upgrade(self) -> None:
        """Make missing tables and columns. Also run after an old snapshot is restored."""
        self.conn.executescript(SCHEMA)
        self._add_new_columns()
        self.conn.commit()

    def _add_new_columns(self) -> None:
        """Bring an older database up to date (adds missing columns)."""
        for table, column, kind in ADDED_COLUMNS:
            rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            names = [row[1] for row in rows]
            if column not in names:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def close(self) -> None:
        self.conn.close()

    # ---------- meta ----------

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        return row[0]

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    # ---------- blocks ----------

    def save_block(self, block: Block, height: int) -> None:
        """Save one block. Side-branch blocks are saved too."""
        data = json.dumps(block.to_dict(), separators=(",", ":"))
        self.conn.execute(
            "INSERT OR IGNORE INTO blocks (hash, height, prev_hash, data, received_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (block.hash_hex(), height, block.header.prev_hash.hex(), data, int(time.time())),
        )
        self.conn.commit()

    def block_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM blocks").fetchone()[0]

    def all_blocks(self) -> list[Block]:
        """Every saved block, parents before children."""
        rows = self.conn.execute(
            "SELECT data FROM blocks ORDER BY height, rowid"
        ).fetchall()
        return [chain.block_from_dict(json.loads(row[0])) for row in rows]

    def best_height(self) -> int:
        """Highest saved block height (-1 if empty). Handy for tests and tools."""
        row = self.conn.execute("SELECT MAX(height) FROM blocks").fetchone()
        if row[0] is None:
            return -1
        return row[0]

    # ---------- rig reports ----------

    def save_rig_flags(self, rig_id: str, flags: list) -> None:
        self.conn.execute(
            "INSERT INTO rig_reports (rig_id, flags, flags_at) VALUES (?, ?, ?) "
            "ON CONFLICT(rig_id) DO UPDATE SET flags = excluded.flags, "
            "flags_at = excluded.flags_at",
            (rig_id, json.dumps(flags), int(time.time())),
        )
        self.conn.commit()

    def save_rig_status(self, rig_id: str, status: dict) -> None:
        self.conn.execute(
            "INSERT INTO rig_reports (rig_id, status, status_at) VALUES (?, ?, ?) "
            "ON CONFLICT(rig_id) DO UPDATE SET status = excluded.status, "
            "status_at = excluded.status_at",
            (rig_id, json.dumps(status), int(time.time())),
        )
        self.conn.commit()

    def rig_report(self, rig_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT flags, status, flags_at, status_at FROM rig_reports WHERE rig_id = ?",
            (rig_id,),
        ).fetchone()
        if row is None:
            return None
        return {"flags": json.loads(row[0]), "status": json.loads(row[1]),
                "flags_at": row[2], "status_at": row[3]}


    # ---------- rigs (the registry) ----------

    RIG_FIELDS = ("rig_id", "key_hash", "rig_class", "city_system", "workers", "paused",
                  "temp_pause_c", "temp_resume_c", "max_flags", "payout_pct", "blackout",
                  "created_at", "health_paused")

    def all_rigs(self) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {', '.join(self.RIG_FIELDS)} FROM rigs ORDER BY rig_id").fetchall()
        result = []
        for row in rows:
            result.append(dict(zip(self.RIG_FIELDS, row)))
        return result

    def save_rig(self, rig: dict) -> None:
        """Add a rig, or replace all of its settings."""
        values = []
        for name in self.RIG_FIELDS:
            values.append(rig[name])
        marks = ", ".join("?" for _ in self.RIG_FIELDS)
        self.conn.execute(
            f"INSERT OR REPLACE INTO rigs ({', '.join(self.RIG_FIELDS)}) VALUES ({marks})",
            values)
        self.conn.commit()

    def delete_rig(self, rig_id: str) -> bool:
        cursor = self.conn.execute("DELETE FROM rigs WHERE rig_id = ?", (rig_id,))
        self.conn.commit()
        return cursor.rowcount > 0

    # ---------- players (the roster) ----------

    PLAYER_FIELDS = ("alias", "first_name", "last_name", "address", "created_at",
                     "password_hash", "crew_tag")

    def all_players(self) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {', '.join(self.PLAYER_FIELDS)} FROM players ORDER BY alias").fetchall()
        result = []
        for row in rows:
            result.append(dict(zip(self.PLAYER_FIELDS, row)))
        return result

    def save_player(self, player: dict) -> None:
        values = []
        for name in self.PLAYER_FIELDS:
            values.append(player[name])
        self.conn.execute(
            f"INSERT OR REPLACE INTO players ({', '.join(self.PLAYER_FIELDS)}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", values)
        self.conn.commit()

    def delete_player(self, alias: str) -> bool:
        cursor = self.conn.execute("DELETE FROM players WHERE alias = ?", (alias,))
        self.conn.commit()
        return cursor.rowcount > 0

    # ---------- stratum bans ----------

    def banned_ips(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT ip, reason FROM stratum_bans").fetchall()
        result = {}
        for ip, reason in rows:
            result[ip] = reason
        return result

    def ban_ip(self, ip: str, reason: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO stratum_bans (ip, reason, at) VALUES (?, ?, ?)",
                          (ip, reason, int(time.time())))
        self.conn.commit()

    def unban_ip(self, ip: str) -> bool:
        cursor = self.conn.execute("DELETE FROM stratum_bans WHERE ip = ?", (ip,))
        self.conn.commit()
        return cursor.rowcount > 0

    # ---------- limited tokens and join codes ----------

    def save_api_token(self, name: str, token_hash: str, scopes: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO api_tokens (name, token_hash, scopes, created_at) "
                          "VALUES (?, ?, ?, ?)", (name, token_hash, scopes, int(time.time())))
        self.conn.commit()

    def api_tokens(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT name, scopes, created_at FROM api_tokens ORDER BY name").fetchall()
        return [{"name": name, "scopes": scopes, "created_at": at} for name, scopes, at in rows]

    def find_api_token(self, token_hash: str) -> dict | None:
        row = self.conn.execute("SELECT name, scopes FROM api_tokens WHERE token_hash = ?",
                                (token_hash,)).fetchone()
        return None if row is None else {"name": row[0], "scopes": row[1]}

    def delete_api_token(self, name: str) -> bool:
        cursor = self.conn.execute("DELETE FROM api_tokens WHERE name = ?", (name,))
        self.conn.commit()
        return cursor.rowcount > 0

    def save_join_code(self, code_hash: str, rig_id: str, rig_class: str, city_system: str,
                       expires_at: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO join_codes (code_hash, rig_id, rig_class, city_system, "
            "expires_at) VALUES (?, ?, ?, ?, ?)",
            (code_hash, rig_id, rig_class, city_system, expires_at))
        self.conn.commit()

    def find_join_code(self, code_hash: str, now: int) -> dict | None:
        row = self.conn.execute(
            "SELECT rig_id, rig_class, city_system FROM join_codes "
            "WHERE code_hash = ? AND expires_at > ?", (code_hash, now)).fetchone()
        if row is None:
            return None
        return {"rig_id": row[0], "rig_class": row[1], "city_system": row[2]}

    def delete_join_code(self, code_hash: str) -> None:
        self.conn.execute("DELETE FROM join_codes WHERE code_hash = ?", (code_hash,))
        self.conn.commit()

    # ---------- admin log (append only) ----------

    def log_admin(self, who: str, ip: str, action: str, detail: str) -> None:
        self.conn.execute("INSERT INTO admin_log (at, who, ip, action, detail) "
                          "VALUES (?, ?, ?, ?, ?)", (int(time.time()), who, ip, action, detail))
        self.conn.commit()

    def admin_log(self, limit: int) -> list[dict]:
        rows = self.conn.execute("SELECT at, who, ip, action, detail FROM admin_log "
                                 "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for at, who, ip, action, detail in rows:
            result.append({"at": at, "who": who, "ip": ip, "action": action, "detail": detail})
        return result

    # ---------- scheduled param changes ----------

    SCHEDULE_FIELDS = ("id", "note", "changes", "revert", "start_at", "end_at", "status",
                       "message", "created_at")

    def add_schedule(self, note: str, changes: dict, start_at: int, end_at: int | None) -> int:
        cursor = self.conn.execute(
            "INSERT INTO scheduled_changes (note, changes, start_at, end_at, status, created_at) "
            "VALUES (?, ?, ?, ?, 'waiting', ?)",
            (note, json.dumps(changes), start_at, end_at, int(time.time())))
        self.conn.commit()
        return int(cursor.lastrowid)

    def schedules(self, statuses: tuple[str, ...] | None = None) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {', '.join(self.SCHEDULE_FIELDS)} FROM scheduled_changes "
            "ORDER BY start_at, id").fetchall()
        result = []
        for row in rows:
            item = dict(zip(self.SCHEDULE_FIELDS, row))
            item["changes"] = json.loads(item["changes"])
            if item["revert"] is not None:
                item["revert"] = json.loads(item["revert"])
            if statuses is None or item["status"] in statuses:
                result.append(item)
        return result

    def update_schedule(self, schedule_id: int, status: str, message: str = "",
                        revert: dict | None = None) -> None:
        if revert is None:
            self.conn.execute("UPDATE scheduled_changes SET status = ?, message = ? WHERE id = ?",
                              (status, message, schedule_id))
        else:
            self.conn.execute("UPDATE scheduled_changes SET status = ?, message = ?, revert = ? "
                              "WHERE id = ?", (status, message, json.dumps(revert), schedule_id))
        self.conn.commit()

def wipe_for_reset(db: Database) -> None:
    """Delete chain and game data. Rigs, players, the log and the Hall of Fame stay."""
    for table in RESET_TABLES:
        db.conn.execute(f"DELETE FROM {table}")   # table names come from our own list
    for key in RESET_META:
        db.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    db.conn.commit()


def load_chain(db: Database) -> Chain | None:
    """Rebuild the chain by replaying every saved block. None if the db is empty."""
    blocks = db.all_blocks()
    if not blocks:
        return None
    c = Chain(blocks[0])
    saved_id = db.get_meta("chain_id")
    if saved_id is not None and saved_id != c.chain_id:
        raise RuntimeError("chain id in meta does not match the genesis block")
    for block in blocks[1:]:
        # "now" = the block's own time, so the 2-minute future rule always passes.
        # That rule is for NEW blocks, not for blocks we already accepted.
        c.add_block(block, now=block.header.timestamp)
    return c


def start_chain(db: Database, genesis: Block) -> Chain:
    """Save a brand new genesis block and return the new chain."""
    c = Chain(genesis)
    db.save_block(genesis, 0)
    db.set_meta("chain_id", c.chain_id)
    return c
