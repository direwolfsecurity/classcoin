"""SQLite storage for blocks and rig reports.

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
"""


class Database:
    """A small wrapper around one SQLite file."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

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
