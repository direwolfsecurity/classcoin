"""Game tables in the database: player state, flags on rigs, game events."""
from __future__ import annotations

import time

from db import Database

STATE_FIELDS = ("alias", "collector", "vault_level", "last_collect_at", "shield_until",
                "joined_at")
EVENT_FIELDS = ("id", "at", "kind", "rig_id", "alias", "other", "amount", "detail")


class GameStore:
    """Reads and writes the game tables."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ---------- player state ----------

    def state(self, alias: str) -> dict:
        """A player's game state. Made the first time we need it."""
        row = self.db.conn.execute(
            f"SELECT {', '.join(STATE_FIELDS)} FROM player_state WHERE alias = ?",
            (alias,)).fetchone()
        if row is not None:
            return dict(zip(STATE_FIELDS, row))
        now = int(time.time())
        self.db.conn.execute("INSERT INTO player_state (alias, joined_at) VALUES (?, ?)",
                             (alias, now))
        self.db.conn.commit()
        return {"alias": alias, "collector": 0, "vault_level": 1, "last_collect_at": 0,
                "shield_until": 0, "joined_at": now}

    def all_states(self) -> list[dict]:
        rows = self.db.conn.execute(
            f"SELECT {', '.join(STATE_FIELDS)} FROM player_state ORDER BY alias").fetchall()
        return [dict(zip(STATE_FIELDS, row)) for row in rows]

    def set_collector(self, alias: str, amount: int) -> None:
        self.state(alias)
        self.db.conn.execute("UPDATE player_state SET collector = ? WHERE alias = ?",
                             (amount, alias))
        self.db.conn.commit()

    def set_shield(self, alias: str, until: int) -> None:
        self.state(alias)
        self.db.conn.execute("UPDATE player_state SET shield_until = ? WHERE alias = ?",
                             (until, alias))
        self.db.conn.commit()

    def recent_income(self, alias: str, since: int) -> dict[str, int]:
        """rig_id -> coins this player earned there since a time (from payout events)."""
        rows = self.db.conn.execute(
            "SELECT rig_id, SUM(amount) FROM game_events WHERE kind = 'payout' AND alias = ? "
            "AND at >= ? GROUP BY rig_id", (alias, since)).fetchall()
        return {rig_id: int(total) for rig_id, total in rows}

    def mark_collected(self, alias: str, left: int, at: int) -> None:
        self.db.conn.execute("UPDATE player_state SET collector = ?, last_collect_at = ? "
                             "WHERE alias = ?", (left, at, alias))
        self.db.conn.commit()

    def total_owed(self) -> int:
        """All coins sitting in collectors (owed by MINE_ESCROW)."""
        row = self.db.conn.execute("SELECT COALESCE(SUM(collector), 0) FROM player_state").fetchone()
        return int(row[0])

    # ---------- flags on rigs ----------

    def flags(self, rig_id: str) -> dict[str, int]:
        """alias -> since (unix time), for one rig."""
        rows = self.db.conn.execute("SELECT alias, since FROM rig_flags WHERE rig_id = ?",
                                    (rig_id,)).fetchall()
        return {alias: since for alias, since in rows}

    def all_flags(self) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        for rig_id, alias, since in self.db.conn.execute(
                "SELECT rig_id, alias, since FROM rig_flags").fetchall():
            result.setdefault(rig_id, {})[alias] = since
        return result

    def flag_rows(self, rig_id: str) -> dict[str, dict]:
        """alias -> {since, drop_after}. drop_after > 0 = a raid-capped flag."""
        rows = self.db.conn.execute(
            "SELECT alias, since, drop_after FROM rig_flags WHERE rig_id = ?", (rig_id,)).fetchall()
        return {alias: {"since": since, "drop_after": drop_after}
                for alias, since, drop_after in rows}

    def set_drop_after(self, rig_id: str, alias: str, when: int) -> None:
        self.db.conn.execute("UPDATE rig_flags SET drop_after = ? WHERE rig_id = ? AND alias = ?",
                             (when, rig_id, alias))
        self.db.conn.commit()

    def add_flag(self, rig_id: str, alias: str, since: int) -> None:
        self.db.conn.execute("INSERT OR IGNORE INTO rig_flags (rig_id, alias, since) "
                             "VALUES (?, ?, ?)", (rig_id, alias, since))
        self.db.conn.commit()

    def remove_flag(self, rig_id: str, alias: str) -> None:
        self.db.conn.execute("DELETE FROM rig_flags WHERE rig_id = ? AND alias = ?",
                             (rig_id, alias))
        self.db.conn.commit()

    def remove_player_flags(self, alias: str) -> None:
        self.db.conn.execute("DELETE FROM rig_flags WHERE alias = ?", (alias,))
        self.db.conn.commit()

    # ---------- game events (takeovers, payouts, collects...) ----------

    def add_event(self, kind: str, rig_id: str = "", alias: str = "", other: str = "",
                  amount: int = 0, detail: str = "") -> None:
        self.db.conn.execute(
            "INSERT INTO game_events (at, kind, rig_id, alias, other, amount, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (int(time.time()), kind, rig_id, alias, other, amount, detail))
        self.db.conn.commit()

    def events(self, kinds: tuple[str, ...], limit: int, alias: str = "",
               rig_id: str = "") -> list[dict]:
        marks = ", ".join("?" for _ in kinds)
        sql = f"SELECT {', '.join(EVENT_FIELDS)} FROM game_events WHERE kind IN ({marks})"
        args: list = list(kinds)
        if alias:
            sql += " AND (alias = ? OR other = ?)"
            args += [alias, alias]
        if rig_id:
            sql += " AND rig_id = ?"
            args.append(rig_id)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        rows = self.db.conn.execute(sql, args).fetchall()
        return [dict(zip(EVENT_FIELDS, row)) for row in rows]

    # ---------- counters ----------

    def get_int(self, key: str) -> int:
        value = self.db.get_meta(key)
        return int(value) if value is not None else 0

    def set_int(self, key: str, value: int) -> None:
        self.db.set_meta(key, str(value))
