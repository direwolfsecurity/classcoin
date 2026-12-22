"""Admin actions: everything the instructor can do.

The admin site (/admin) and coinctl both call these functions. Every
action is written to the admin_log table (who, from where, what).

Rule changes are real governance transactions, signed by the admin key
and mined into a block. They start with the NEXT block. Pausing the
network and managing rigs and players are server settings, not chain
rules, so they happen at once.
"""
from __future__ import annotations

import csv
import io
import ipaddress
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import chain
import db as dbmod
import explorer
import params
import stratum
import tx as txmod
from chain import Block, Chain
from game.players import hash_password, is_password_hash, new_password
from node import Node, SubmitError
from tx import TxError

log = logging.getLogger("admin")

ALIAS_PATTERN = re.compile(r"^[a-z][a-z0-9._-]{1,19}$")    # like jsmith, a_koval or a.koval
SNAPSHOT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
NAME_MAX = 40
CITY_SYSTEM_MAX = 60
MEMO_MAX = txmod.MEMO_MAX
RESET_WORD = "RESET"


class AdminError(ValueError):
    """An admin action was refused. The message says why, in plain English."""


@dataclass(frozen=True)
class Who:
    """Who did an action, for the log."""

    name: str   # "web" or "coinctl"
    ip: str


def new_genesis(keys: dict[str, str], genesis_difficulty: int) -> Block:
    """A brand new genesis block with a new chain id, using the server's keys."""
    system = {}
    for name in chain.SYSTEM_NAMES:
        system[name] = address_of(keys[name])
    target = max(1, chain.MAX_TARGET // max(1, genesis_difficulty))
    return chain.make_genesis(chain.new_chain_id(), address_of(keys["admin"]), system,
                              int(time.time()), chain.target_to_bits(target))


def address_of(key_hex: str) -> str:
    return txmod.address_from_pubkey(txmod.pubkey_hex(txmod.private_key_from_hex(key_hex)))


class Admin:
    """All admin actions for one node."""

    def __init__(self, node: Node, keys: dict[str, str], data_dir: Path,
                 genesis_difficulty: int) -> None:
        self.node = node
        self.db = node.db
        self.keys = keys
        self.data_dir = data_dir
        self.genesis_difficulty = genesis_difficulty

    @property
    def chain(self) -> Chain:
        return self.node.chain

    def _log(self, who: Who, action: str, detail: Any = "") -> None:
        text = detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True)
        self.db.log_admin(who.name, who.ip, action, text)
        log.info("ADMIN %s (%s from %s): %s", action, who.name, who.ip, text)

    # ---------- Status ----------

    def status(self) -> dict[str, Any]:
        stats = explorer.chain_stats(self.chain)
        pool = self.node.pool
        return {
            "chain_id": self.chain.chain_id,
            "height": stats["height"],
            "difficulty": stats["difficulty"],
            "hashrate": stats["hashrate"],
            "supply_coins": stats["supply_coins"],
            "burned_coins": stats["burned_coins"],
            "mempool": len(self.node.mempool),
            "network_paused": pool.network_paused if pool else False,
            "rigs_registered": len(pool.rigs) if pool else 0,
            "rigs_online": pool.connected_rigs() if pool else [],
            "players": len(self.db.all_players()),
            "schedules_waiting": len(self.db.schedules(("waiting",))),
            "schedules_active": len(self.db.schedules(("active",))),
            "system_accounts": explorer.system_accounts(self.chain),
            "game": self.node.game.escrow_check() if self.node.game else None,
        }

    # ---------- Live params (governance transactions) ----------

    def params_view(self) -> list[dict[str, Any]]:
        """Every live param: description, current value, default, history."""
        history: dict[str, list] = {}
        for change in self.chain.params.history:
            history.setdefault(change.name, []).append({
                "height": change.height,
                "old": params.show_value(change.name, change.old_value),
                "new": params.show_value(change.name, change.new_value),
                "txid": change.txid,
            })
        result = []
        for name, param in params.PARAMS.items():
            value = self.chain.params.get(name)
            result.append({
                "name": name,
                "group": param.group,
                "kind": param.kind,
                "description": param.description,
                "value": params.show_value(name, value, self.node.skin.unit),
                "default": params.show_value(name, param.default, self.node.skin.unit),
                "choices": list(param.choices),
                "history": history.get(name, []),
            })
        return result

    def read_changes(self, texts: dict[str, str]) -> dict[str, Any]:
        """Typed text -> checked values. Raises AdminError."""
        if not texts:
            raise AdminError("no changes given")
        changes = {}
        try:
            for name, text in texts.items():
                changes[name] = params.read_value(name, str(text))
            self.chain.params.check_changes(changes)
        except params.ParamError as err:
            raise AdminError(str(err)) from None
        return changes

    def set_params(self, texts: dict[str, str], who: Who) -> str:
        """Sign and send a governance tx. It applies from the block after it is mined."""
        changes = self.read_changes(texts)
        txid = self._send_governance(changes)
        self._log(who, "param set", {"changes": texts, "txid": txid})
        return txid

    def _send_governance(self, changes: dict[str, Any]) -> str:
        admin_key = txmod.private_key_from_hex(self.keys["admin"])
        nonce = self.node.mempool.next_nonce(self.chain.admin_address)
        t = txmod.make_governance(admin_key, params.changes_to_memo(changes), nonce,
                                  self.chain.chain_id)
        try:
            return self.node.submit_tx(t.to_dict())
        except SubmitError as err:
            raise AdminError(f"governance tx refused: {err}") from None

    # ---------- Scheduled changes ("2x reward from 13:00 to 13:15") ----------

    def schedule(self, texts: dict[str, str], start_at: int, end_at: int | None,
                 note: str, who: Who) -> int:
        changes = self.read_changes(texts)
        if end_at is not None and end_at <= start_at:
            raise AdminError("the end time must be after the start time")
        if len(note) > NAME_MAX:
            raise AdminError(f"the note is longer than {NAME_MAX} characters")
        schedule_id = self.db.add_schedule(note, changes, start_at, end_at)
        self._log(who, "schedule add", {"id": schedule_id, "changes": texts, "note": note,
                                        "start_at": start_at, "end_at": end_at})
        return schedule_id

    def schedules_view(self) -> list[dict[str, Any]]:
        result = []
        for item in self.db.schedules():
            shown = {}
            for name, value in item["changes"].items():
                shown[name] = params.show_value(name, value)
            item["changes_shown"] = shown
            result.append(item)
        return result

    def cancel_schedule(self, schedule_id: int, who: Who) -> None:
        """Cancel a waiting change. An ACTIVE one changes back now."""
        for item in self.db.schedules(("waiting", "active")):
            if item["id"] == schedule_id:
                if item["status"] == "active" and item["revert"]:
                    self._send_governance(item["revert"])
                self.db.update_schedule(schedule_id, "cancelled", "cancelled by the instructor")
                self._log(who, "schedule cancel", {"id": schedule_id})
                return
        raise AdminError(f"no waiting or active schedule {schedule_id}")

    def tick(self, now: int | None = None) -> None:
        """Start and end scheduled changes. classcoind calls this every few seconds."""
        if now is None:
            now = int(time.time())
        for item in self.db.schedules(("waiting",)):
            if item["start_at"] <= now:
                self._start_schedule(item, now)
        for item in self.db.schedules(("active",)):
            if item["end_at"] is not None and item["end_at"] <= now:
                self._end_schedule(item)

    def _start_schedule(self, item: dict, now: int) -> None:
        revert = {}
        for name in item["changes"]:
            revert[name] = self.chain.params.get(name)
        try:
            self._send_governance(item["changes"])
        except AdminError as err:
            self.db.update_schedule(item["id"], "failed", str(err))
            log.error("Scheduled change %s failed: %s", item["id"], err)
            return
        status = "done" if item["end_at"] is None else "active"
        self.db.update_schedule(item["id"], status, "started", revert)
        self._announce_schedule(item, started=True)

    def _end_schedule(self, item: dict) -> None:
        try:
            self._send_governance(item["revert"])
        except AdminError as err:
            self.db.update_schedule(item["id"], "failed", f"could not change back: {err}")
            log.error("Scheduled change %s could not change back: %s", item["id"], err)
            return
        self.db.update_schedule(item["id"], "done", "changed back")
        self._announce_schedule(item, started=False)

    def _announce_schedule(self, item: dict, started: bool) -> None:
        note = item["note"] or "Scheduled change"
        if started and item["end_at"] is not None:
            until = time.strftime("%H:%M", time.localtime(item["end_at"]))
            text = f"{note.upper()} starts now, until {until}"
        elif started:
            text = f"{note.upper()} starts now"
        else:
            text = f"{note.upper()} is over"
        self.node.feed.publish("announce", {"text": text})

    # ---------- Pausing the whole network (server setting) ----------

    def set_paused(self, paused: bool, who: Who) -> None:
        self.node.pool.set_network_paused(paused)
        self.db.set_meta("network_paused", "1" if paused else "0")
        word = self.node.skin.producing.upper()
        self.node.feed.publish("announce", {"text": f"{word} PAUSED" if paused
                                            else f"{word} RESUMED"})
        self.node.publish_dashboard()
        self._log(who, "pause" if paused else "resume")

    def restore_pause_setting(self) -> None:
        """At startup: pause again if the network was paused before."""
        if self.db.get_meta("network_paused") == "1":
            self.node.pool.set_network_paused(True)
            log.info("The network is PAUSED (it was paused before the restart).")

    # ---------- Rigs ----------

    def load_rigs_into_pool(self) -> None:
        rigs = {}
        for row in self.db.all_rigs():
            rigs[row["rig_id"]] = stratum.rig_from_row(row)
        self.node.pool.set_rigs(rigs)
        self.node.pool.banned_ips = self.db.banned_ips()

    def import_rigs_file(self, path: Path) -> int:
        """First start only: copy rigs.toml into the empty registry."""
        if self.db.all_rigs():
            return 0
        rigs = stratum.load_rigs(path)
        for rig in rigs.values():
            self.db.save_rig(stratum.rig_to_row(rig, int(time.time())))
        if rigs:
            log.info("Imported %d rig(s) from %s. Manage them on the admin site now.",
                     len(rigs), path)
        return len(rigs)

    def rigs_view(self) -> list[dict[str, Any]]:
        online = self.node.pool.connected_rigs()
        result = []
        for row in self.db.all_rigs():
            row = dict(row)
            del row["key_hash"]          # never show even the hash
            row["online"] = row["rig_id"] in online
            result.append(row)
        return result

    def _rig_row(self, rig_id: str) -> dict:
        for row in self.db.all_rigs():
            if row["rig_id"] == rig_id:
                return row
        raise AdminError(f"no rig called {rig_id}")

    def add_rig(self, rig_id: str, rig_class: str, city_system: str, who: Who) -> str:
        """Register a rig. Returns its NEW key (shown once; we keep only a hash)."""
        rig_id = rig_id.strip().lower()
        if not stratum.is_rig_id(rig_id):
            raise AdminError("rig id: a-z, 0-9 and -, at most 20 characters")
        if any(row["rig_id"] == rig_id for row in self.db.all_rigs()):
            raise AdminError(f"rig {rig_id} already exists")
        if rig_class not in stratum.RIG_CLASSES:
            raise AdminError("class must be dedicated or city")
        key = stratum.new_rig_key()
        rig = stratum.Rig(rig_id=rig_id, key_hash=stratum.hash_rig_key(key), rig_class=rig_class,
                          city_system=self._clean_text(city_system, CITY_SYSTEM_MAX))
        self.db.save_rig(stratum.rig_to_row(rig, int(time.time())))
        self.load_rigs_into_pool()
        self._log(who, "rig add", {"rig_id": rig_id, "class": rig_class})
        return key

    def rotate_rig_key(self, rig_id: str, who: Who) -> str:
        """New key for a rig. Connected sessions with the old key are dropped."""
        row = self._rig_row(rig_id)
        key = stratum.new_rig_key()
        row["key_hash"] = stratum.hash_rig_key(key)
        self.db.save_rig(row)
        self.load_rigs_into_pool()
        self._log(who, "rig key", {"rig_id": rig_id})
        return key

    def remove_rig(self, rig_id: str, who: Who) -> None:
        if not self.db.delete_rig(rig_id):
            raise AdminError(f"no rig called {rig_id}")
        self.load_rigs_into_pool()
        self._log(who, "rig remove", {"rig_id": rig_id})

    def update_rig(self, rig_id: str, fields: dict[str, str], who: Who) -> None:
        """Change a rig's settings. Pushed to the miner at once with rig.config."""
        row = self._rig_row(rig_id)
        for name, text in fields.items():
            row[name] = self._rig_value(name, str(text).strip())
        pause_c = row["temp_pause_c"]
        resume_c = row["temp_resume_c"]
        if pause_c is not None and resume_c is not None and resume_c >= pause_c:
            raise AdminError("temp_resume_c must be lower than temp_pause_c")
        self.db.save_rig(row)
        self.load_rigs_into_pool()
        self._log(who, "rig set", {"rig_id": rig_id, "fields": fields})

    def set_health_pause(self, rig_id: str, paused: bool, who: Who) -> bool:
        """A service check failed (or works again). Returns True if anything changed.

        This is separate from the instructor's own pause: a check that passes
        can never start a rig the instructor paused.
        """
        row = self._rig_row(rig_id)
        if bool(row["health_paused"]) == paused:
            return False
        row["health_paused"] = int(paused)
        self.db.save_rig(row)
        self.load_rigs_into_pool()
        self._log(who, "rig health pause" if paused else "rig health resume", {"rig_id": rig_id})
        return True

    def _rig_value(self, name: str, text: str) -> Any:
        """Check one rig setting typed by the instructor. '' means 'use the default'."""
        numbers = {"workers": (0, 64), "temp_pause_c": (40, 79), "temp_resume_c": (30, 78),
                   "max_flags": (1, 20), "payout_pct": (0, 1000)}
        if name in numbers:
            low, high = numbers[name]
            if text == "" and name != "payout_pct":
                return None
            if not text.isdigit() or not low <= int(text) <= high:
                raise AdminError(f"{name} must be a whole number from {low} to {high}")
            return int(text)
        if name in ("paused", "blackout"):
            if text.lower() not in ("true", "false", "1", "0", "on", "off"):
                raise AdminError(f"{name} must be true or false")
            return 1 if text.lower() in ("true", "1", "on") else 0
        if name == "rig_class":
            if text not in stratum.RIG_CLASSES:
                raise AdminError("class must be dedicated or city")
            return text
        if name == "city_system":
            return self._clean_text(text, CITY_SYSTEM_MAX)
        raise AdminError(f"unknown rig setting: {name}")

    def _clean_text(self, text: str, limit: int) -> str:
        text = text.strip()
        if len(text) > limit or not text.isprintable():
            raise AdminError(f"text must be printable and at most {limit} characters")
        return text

    def kick(self, rig_id: str, ip: str, who: Who) -> int:
        count = self.node.pool.kick(rig_id=rig_id, ip=ip)
        self._log(who, "kick", {"rig_id": rig_id, "ip": ip, "sessions": count})
        return count

    def ban(self, ip: str, reason: str, who: Who) -> int:
        """Ban an IP from the pool and drop its connections."""
        ip = self._check_ip(ip)
        self.db.ban_ip(ip, self._clean_text(reason, NAME_MAX))
        self.node.pool.banned_ips = self.db.banned_ips()
        count = self.node.pool.kick(ip=ip)
        self._log(who, "ban", {"ip": ip, "reason": reason})
        return count

    def unban(self, ip: str, who: Who) -> None:
        if not self.db.unban_ip(self._check_ip(ip)):
            raise AdminError(f"{ip} is not banned")
        self.node.pool.banned_ips = self.db.banned_ips()
        self._log(who, "unban", {"ip": ip})

    def _check_ip(self, ip: str) -> str:
        try:
            return str(ipaddress.ip_address(ip.strip()))
        except ValueError:
            raise AdminError(f"{ip!r} is not an IP address") from None

    def bans_view(self) -> dict[str, str]:
        return self.db.banned_ips()

    # ---------- Players (the roster) ----------

    def players_view(self) -> list[dict[str, Any]]:
        """Admin only: this includes REAL names."""
        result = []
        for player in self.db.all_players():
            player = dict(player)
            if player["address"]:
                player["balance_coins"] = txmod.format_coins(
                    self.chain.ledger.balance(player["address"]))
            else:
                player["balance_coins"] = ""
            game = self.node.game
            player["shield_until"] = game.shield_until(player["alias"]) if game else 0
            del player["password_hash"]                # never send hashes, not even to admin
            player["has_password"] = self._has_password(player["alias"])
            result.append(player)
        return result

    def _has_password(self, alias: str) -> bool:
        found = self._find_player(alias)
        return found is not None and found["password_hash"] != ""

    def _check_alias(self, alias: str) -> str:
        alias = alias.strip().lower()
        if not ALIAS_PATTERN.match(alias):
            raise AdminError(f"alias {alias!r}: 2-20 characters, a-z first, then a-z 0-9 . _ -")
        if alias in chain.SYSTEM_NAMES or alias == "admin":
            raise AdminError(f"alias {alias!r} is reserved")
        return alias

    def _check_name(self, name: str) -> str:
        return self._clean_text(name, NAME_MAX)

    def _find_player(self, alias: str) -> dict | None:
        for player in self.db.all_players():
            if player["alias"] == alias:
                return player
        return None

    def add_player(self, alias: str, first: str, last: str, address: str, who: Who) -> None:
        alias = self._check_alias(alias)
        if self._find_player(alias) is not None:
            raise AdminError(f"alias {alias} is already taken")
        self._save_player(alias, first, last, address)
        self._log(who, "player add", {"alias": alias})

    def _save_player(self, alias: str, first: str, last: str, address: str) -> None:
        address = address.strip().lower()
        if address and not txmod.is_address(address):
            raise AdminError(f"{address!r} is not an address")
        old = self._find_player(alias)
        self.db.save_player({"alias": alias, "first_name": self._check_name(first),
                             "last_name": self._check_name(last), "address": address,
                             "created_at": old["created_at"] if old else int(time.time()),
                             "password_hash": old["password_hash"] if old else "",
                             "crew_tag": old["crew_tag"] if old else ""})
        self.node.load_aliases()

    def import_roster(self, csv_text: str, who: Who) -> dict[str, int]:
        """CSV with a header: first,last,alias (address is optional).

        New aliases are added. Existing aliases get their names updated and
        keep their address. Nobody is deleted.

        An optional password_hash column (from export_roster on another
        resource server) gives the same password on both. It is used only
        for a player who has no password here yet.
        """
        reader = csv.DictReader(io.StringIO(csv_text.lstrip("﻿")))
        if reader.fieldnames is None:
            raise AdminError("the CSV is empty")
        columns = [name.strip().lower() for name in reader.fieldnames]
        for needed in ("first", "last", "alias"):
            if needed not in columns:
                raise AdminError("the CSV needs a header line: first,last,alias")
        added = 0
        updated = 0
        for number, raw in enumerate(reader, start=2):
            row = {}
            for key, value in raw.items():
                row[(key or "").strip().lower()] = (value or "").strip()
            try:
                alias = self._check_alias(row["alias"])
                old = self._find_player(alias)
                address = row.get("address", "") or (old["address"] if old else "")
                stored = row.get("password_hash", "")
                if stored and not is_password_hash(stored):
                    raise AdminError("password_hash is not one of ours")
                self._save_player(alias, row["first"], row["last"], address)
                if stored and (old is None or old["password_hash"] == ""):
                    player = self._find_player(alias)
                    player["password_hash"] = stored
                    self.db.save_player(player)
            except AdminError as err:
                raise AdminError(f"line {number}: {err}") from None
            if old is None:
                added += 1
            else:
                updated += 1
        self._log(who, "roster import", {"added": added, "updated": updated})
        return {"added": added, "updated": updated}

    def export_roster(self, who: Who) -> str:
        """The roster as a CSV for ANOTHER resource server: addresses and password hashes too.

        Keep it private. A hash is not a password, but weak passwords can be guessed from it.
        """
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["first", "last", "alias", "address", "password_hash"])
        for player in self.db.all_players():
            writer.writerow([player["first_name"], player["last_name"], player["alias"],
                             player["address"], player["password_hash"]])
        self._log(who, "roster export")
        return out.getvalue()

    def sync_players(self, items: list[dict], who: Who) -> dict[str, Any]:
        """Another program (ForgeRange) owns the roster and sends all of it.

        Adds new aliases and sets addresses. One bad line never stops the rest.
        Nobody is deleted: players who are not in the list are only reported,
        because removing a player also removes what the game owes them.
        """
        added, changed, skipped, seen = [], [], [], set()
        for item in items:
            name = str(item.get("alias", ""))
            try:
                alias = self._check_alias(name)
                if alias in seen:
                    raise AdminError("two players would have the same alias here")
                seen.add(alias)
                old = self._find_player(alias)
                address = str(item.get("address") or "").strip().lower()
                if address and address != (old["address"] if old else ""):
                    owner = self._address_owner(address)
                    if owner not in ("", alias):
                        raise AdminError("that address belongs to another player")
                if old is None:
                    self._save_player(alias, "", "", address)
                    added.append(alias)
                elif address and address != old["address"]:
                    self._save_player(alias, old["first_name"], old["last_name"], address)
                    changed.append(alias)
            except AdminError as err:
                skipped.append({"alias": name[:40], "reason": str(err)})
        extra = [p["alias"] for p in self.db.all_players() if p["alias"] not in seen]
        if added or changed:
            self._log(who, "roster sync", {"added": added, "changed": changed})
        return {"added": added, "changed": changed, "skipped": skipped, "not_in_list": extra}

    def _address_owner(self, address: str) -> str:
        for player in self.db.all_players():
            if player["address"] == address:
                return player["alias"]
        return ""

    def remove_player(self, alias: str, who: Who) -> None:
        alias = alias.strip().lower()
        if not self.db.delete_player(alias):
            raise AdminError(f"no player {alias}")
        if self.node.game is not None:
            self.node.game.store.remove_player_flags(alias)
        self.node.load_aliases()
        self._log(who, "player remove", {"alias": alias})

    def rename_player(self, old_alias: str, new_alias: str, who: Who) -> None:
        player = self._find_player(old_alias.strip().lower())
        if player is None:
            raise AdminError(f"no player {old_alias}")
        new_alias = self._check_alias(new_alias)
        if self._find_player(new_alias) is not None:
            raise AdminError(f"alias {new_alias} is already taken")
        self.db.delete_player(player["alias"])
        player["alias"] = new_alias
        self.db.save_player(player)
        self.node.load_aliases()
        self._log(who, "player alias", {"old": old_alias, "new": new_alias})

    def set_player_address(self, alias: str, address: str, who: Who) -> None:
        player = self._find_player(alias.strip().lower())
        if player is None:
            raise AdminError(f"no player {alias}")
        self._save_player(player["alias"], player["first_name"], player["last_name"], address)
        self._log(who, "player address", {"alias": player["alias"], "address": address})

    def set_password(self, alias: str, who: Who) -> str:
        """Give a player a new starting password. Returns it (shown once)."""
        player = self._find_player(alias.strip().lower())
        if player is None:
            raise AdminError(f"no player {alias}")
        password = new_password()
        player["password_hash"] = hash_password(password)
        self.db.save_player(player)
        self._log(who, "player password", {"alias": player["alias"]})
        return password

    def passwords_for_new_players(self, who: Who) -> dict[str, str]:
        """Starting passwords for every player who has none yet (to print and hand out)."""
        result = {}
        for player in self.db.all_players():
            if player["password_hash"] == "":
                result[player["alias"]] = self.set_password(player["alias"], who)
        return result

    def set_shield(self, alias: str, minutes: int, who: Who) -> int:
        """Shield a player for some minutes (0 = remove their shield). Returns the end time."""
        if self.node.game is None:
            raise AdminError("the game is not running")
        if self._find_player(alias.strip().lower()) is None:
            raise AdminError(f"no player {alias}")
        if minutes < 0 or minutes > 10_080:
            raise AdminError("minutes must be 0 to 10080 (one week)")
        until = self.node.game.grant_shield(alias.strip().lower(), minutes)
        self._log(who, "shield", {"alias": alias, "minutes": minutes})
        return until

    def rotate_flag_secret(self, who: Who) -> None:
        """Every flag file on every rig stops working. Players copy their new token."""
        if self.node.game is None:
            raise AdminError("the game is not running")
        self.node.game.tokens.rotate()
        self._log(who, "rotate flag secret")

    # ---------- Moving coins from CENTRAL_BANK ----------

    def airdrop(self, to_text: str, amount_text: str, memo: str, who: Who) -> str:
        """A real on-chain transfer from CENTRAL_BANK (to a player, or to fund the bank)."""
        to = self.node.resolve(to_text)
        if to is None:
            raise AdminError(f"{to_text!r} is not an address or a player alias with an address")
        try:
            amount = txmod.parse_coins(amount_text)
        except TxError as err:
            raise AdminError(str(err)) from None
        if amount <= 0:
            raise AdminError("amount must be more than zero")
        if len(memo) > MEMO_MAX:
            raise AdminError(f"memo is longer than {MEMO_MAX} characters")
        bank_key = txmod.private_key_from_hex(self.keys["CENTRAL_BANK"])
        bank = self.chain.system_addresses["CENTRAL_BANK"]
        if self.chain.ledger.balance(bank) < amount:
            raise AdminError("CENTRAL_BANK does not have that many coins "
                             f"(it has {txmod.format_coins(self.chain.ledger.balance(bank))})")
        t = txmod.make_transfer(bank_key, to, amount, 0, self.node.mempool.next_nonce(bank),
                                self.chain.chain_id, memo)
        try:
            txid = self.node.submit_tx(t.to_dict())
        except SubmitError as err:
            raise AdminError(f"transfer refused: {err}") from None
        self._log(who, "airdrop", {"to": to_text, "amount": amount_text, "memo": memo,
                                   "txid": txid})
        return txid

    # ---------- Danger zone: snapshot, restore, reset ----------

    def snapshot_dir(self) -> Path:
        return self.data_dir / "snapshots"

    def snapshot(self, name: str, who: Who) -> str:
        """Copy the whole database to data/snapshots/NAME.db (safe while running)."""
        if name == "":
            name = time.strftime("snap-%Y%m%d-%H%M%S")
        if not SNAPSHOT_PATTERN.match(name):
            raise AdminError("snapshot name: a-z, 0-9, _ and -, at most 40 characters")
        folder = self.snapshot_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.db"
        if path.exists():
            raise AdminError(f"snapshot {name} already exists")
        target = sqlite3.connect(str(path))
        try:
            self.db.conn.backup(target)
        finally:
            target.close()
        self._log(who, "snapshot", {"name": name, "height": self.chain.height})
        return name

    def snapshots_view(self) -> list[dict[str, Any]]:
        folder = self.snapshot_dir()
        if not folder.is_dir():
            return []
        result = []
        for path in sorted(folder.glob("*.db")):
            result.append({"name": path.stem, "bytes": path.stat().st_size,
                           "at": int(path.stat().st_mtime)})
        return result

    def restore(self, name: str, who: Who) -> None:
        """Put a snapshot back: chain, rigs, players, everything in it."""
        if not SNAPSHOT_PATTERN.match(name):
            raise AdminError("bad snapshot name")
        path = self.snapshot_dir() / f"{name}.db"
        if not path.exists():
            raise AdminError(f"no snapshot called {name}")
        self.snapshot("", Who(who.name, who.ip))   # safety copy of NOW, first
        tokens = self.db.conn.execute("SELECT * FROM api_tokens").fetchall()
        source = sqlite3.connect(str(path))
        try:
            source.backup(self.db.conn)
        finally:
            source.close()
        self.db.upgrade()                          # the snapshot may be from an older version
        # Limited tokens stay as they are NOW: a removed token must not come back to life.
        self.db.conn.execute("DELETE FROM api_tokens")
        self.db.conn.execute("DELETE FROM join_codes")
        self.db.conn.executemany("INSERT INTO api_tokens VALUES (?, ?, ?, ?)", tokens)
        self.db.conn.commit()
        restored = dbmod.load_chain(self.db)
        if restored is None:
            raise AdminError("that snapshot has no chain in it")
        self._switch_to(restored)
        self._log(who, "restore", {"name": name, "height": restored.height})

    def reset(self, confirm: str, who: Who) -> str:
        """TOTAL RESET: new genesis, new chain id, zero coins for everyone.

        Kept: rigs, players, server keys, the admin log, the Hall of Fame.
        A snapshot is taken first, just in case.
        """
        if confirm != RESET_WORD:
            raise AdminError(f"type {RESET_WORD} to confirm")
        before = self.snapshot("", who)
        old_id = self.chain.chain_id
        dbmod.wipe_for_reset(self.db)
        fresh = dbmod.start_chain(self.db, new_genesis(self.keys, self.genesis_difficulty))
        self._switch_to(fresh)
        if self.node.game is not None:
            self.node.game.after_reset()
        self._log(who, "RESET", {"old_chain": old_id, "new_chain": fresh.chain_id,
                                 "snapshot_before": before})
        return fresh.chain_id

    def _switch_to(self, new_chain: Chain) -> None:
        self.node.replace_chain(new_chain)
        self.node.load_aliases()
        self.load_rigs_into_pool()
        self.node.pool.set_network_paused(self.db.get_meta("network_paused") == "1")

    def log_view(self, limit: int = 200) -> list[dict[str, Any]]:
        return self.db.admin_log(limit)

