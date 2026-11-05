"""The game engine: flags in, payouts out, collect.

The money flow (every arrow is a real on-chain transfer, or a coinbase):

  rig finds a block  ->  coinbase pays MINE_ESCROW
  the game splits it ->  collectors (IOUs: coins MINE_ESCROW owes players)
                         baseline income for every player
                         nobody earning / over the cap / blackout -> CENTRAL_BANK
  payout multiplier > 100%  ->  extra paid CENTRAL_BANK -> MINE_ESCROW first
  player collects    ->  MINE_ESCROW -> player's address (up to the vault size)

Promise kept at all times: MINE_ESCROW holds at least everything in all
collectors. The game never promises a coin it doesn't have.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import explorer
import tx as txmod
from chain import Block
from game import rigs as rigmod
from game.players import FlagTokens, GameError, GameRequests, LinkChallenges
from game.store import GameStore
from node import Node, SubmitError

log = logging.getLogger("game")

OWED_KEY = "game_owed_to_bank"         # coins waiting to go MINE_ESCROW -> CENTRAL_BANK
LAST_HEIGHT_KEY = "game_last_height"   # the last block the game paid out
FEED_KINDS = ("takeover", "flag_lost", "flag_new")


class Game:
    """Rigs, flags, payouts, collectors and collecting."""

    def __init__(self, node: Node, keys: dict[str, str]) -> None:
        self.node = node
        self.keys = keys
        self.store = GameStore(node.db)
        self.tokens = FlagTokens(node.db)
        self.links = LinkChallenges()
        self.requests = GameRequests()
        self.warnings: list[str] = []   # shown on the admin page

    # ---------- Helpers ----------

    @property
    def chain(self):
        return self.node.chain

    def param(self, name: str) -> Any:
        return self.chain.params.get(name)

    def roster(self) -> dict[str, dict]:
        players = {}
        for player in self.node.db.all_players():
            players[player["alias"]] = player
        return players

    def player_by_address(self, address: str) -> dict | None:
        for player in self.node.db.all_players():
            if player["address"] == address:
                return player
        return None

    def system(self, name: str) -> str:
        return self.chain.system_addresses[name]

    def _send(self, from_name: str, to: str, amount: int, memo: str) -> str:
        """A real transfer from a server account. Server accounts pay no fee."""
        key = txmod.private_key_from_hex(self.keys[from_name])
        sender = self.system(from_name)
        t = txmod.make_transfer(key, to, amount, 0, self.node.mempool.next_nonce(sender),
                                self.chain.chain_id, memo[:txmod.MEMO_MAX])
        return self.node.submit_tx(t.to_dict())

    def spendable(self, address: str) -> int:
        """Balance after everything already waiting in the mempool."""
        return self.node.mempool.balance_after(address)

    def announce(self, text: str) -> None:
        self.node.feed.publish("announce", {"text": text})

    # ---------- Flags ----------

    def judge_flags(self, reported: list[dict]) -> list[str]:
        """Which reported flags count: real players, with the right token."""
        players = self.roster()
        valid = []
        for item in reported:
            alias = str(item.get("name", "")).strip().lower()
            token = str(item.get("token", ""))
            if alias not in players or alias in valid:
                continue
            # LAB TOGGLE: check_flag_tokens. False = any real player's name counts,
            # token or not (flag spoofing lab).
            if self.param("check_flag_tokens") and not self.tokens.valid(alias, token):
                continue
            valid.append(alias)
        return valid

    def on_flags(self, rig_id: str, reported: list[dict]) -> None:
        """A rig sent rig.flags. Update who holds it and announce takeovers."""
        now = int(time.time())
        valid = self.judge_flags(reported)
        current = self.store.flags(rig_id)
        gained, lost = rigmod.changes(current, valid)
        for alias in gained:
            self.store.add_flag(rig_id, alias, now)
            self.store.state(alias)
            self.store.add_event("flag_new", rig_id, alias)
        for alias in lost:
            self.store.remove_flag(rig_id, alias)
            self._flag_lost(rig_id, alias, gained)
        if gained or lost:
            self.node.publish_dashboard()

    def _flag_lost(self, rig_id: str, defender: str, gained: list[str]) -> None:
        if gained:
            attacker = gained[0]
            self.store.add_event("takeover", rig_id, attacker, defender)
            text = f"{attacker} knocked {defender} off {rig_id}"
        else:
            self.store.add_event("flag_lost", rig_id, "", defender)
            text = f"{defender} lost their {self.node.skin.flag} on {rig_id}"
        log.info("TAKEOVER: %s", text)
        self.announce(text.upper() if gained else text)

    def holders_view(self) -> dict[str, list[dict]]:
        """For the rig map: who holds each rig, oldest first, and for how long."""
        now = int(time.time())
        result: dict[str, list[dict]] = {}
        for rig_id, flags in self.store.all_flags().items():
            limit = self._max_flags(rig_id)
            holders = rigmod.counted_holders(flags, len(flags))
            rows = []
            for place, holder in enumerate(holders):
                rows.append({"alias": holder.alias, "minutes": rigmod.minutes_held(holder, now),
                             "counted": place < limit})
            result[rig_id] = rows
        return result

    def feed_view(self, limit: int = 10) -> list[dict]:
        return self.store.events(FEED_KINDS, limit)

    def _max_flags(self, rig_id: str) -> int:
        rig = self.node.pool.rigs.get(rig_id) if self.node.pool else None
        if rig is not None and rig.max_flags is not None:
            return rig.max_flags
        return self.param("max_flags_per_rig")

    # ---------- Blocks: pay out ----------

    def on_block(self, block: Block, height: int) -> None:
        """A new block on the tip. If a rig found it, pay out its reward."""
        if height <= self.store.get_int(LAST_HEIGHT_KEY):
            return                       # already paid (or an old block)
        self.store.set_int(LAST_HEIGHT_KEY, height)
        coinbase = block.txs[0]
        if coinbase.to != self.system("MINE_ESCROW") or coinbase.amount == 0:
            return                       # a personal miner's block: not the game's coins
        rig_id = explorer.found_by(block)
        payouts, to_bank = self.plan_payout(rig_id, coinbase.amount)
        to_bank += self._credit_collectors(payouts, rig_id, height)
        self._owe_bank(to_bank)
        self.sweep_to_bank()

    def plan_payout(self, rig_id: str, reward: int) -> tuple[dict[str, int], int]:
        """Who gets what from one rig block. Returns (alias -> coins, coins for CENTRAL_BANK)."""
        rig = self.node.pool.rigs.get(rig_id) if self.node.pool else None
        if rig is None or rig.blackout:
            return {}, reward            # blackout or unknown rig: the house wins
        players = sorted(self.roster())
        payouts: dict[str, int] = {}
        rest = reward
        if players:
            each = min(self.param("baseline_income_per_block"), reward // len(players))
            for alias in players:
                payouts[alias] = each
            rest = reward - each * len(players)
        holders = rigmod.counted_holders(self.store.flags(rig_id), self._max_flags(rig_id))
        if not holders:
            return payouts, rest         # nobody holds the rig: the house wins
        to_bank = 0
        pot = rest * min(rig.payout_pct, 100) // 100
        to_bank += rest - pot            # a multiplier under 100% keeps some for the bank
        if rig.payout_pct > 100:
            pot += self._multiplier_bonus(rig_id, rest * (rig.payout_pct - 100) // 100)
        holder_weights = rigmod.weights(holders, self.param("split_mode"), int(time.time()),
                                        self.param("hold_cap_minutes"), self.param("ranked_split"))
        for alias, share in rigmod.split(pot, holders, holder_weights).items():
            payouts[alias] = payouts.get(alias, 0) + share
        return payouts, to_bank

    def _multiplier_bonus(self, rig_id: str, bonus: int) -> int:
        """Extra pay for a slow rig, paid by CENTRAL_BANK. Skipped if the bank can't pay."""
        if bonus <= 0:
            return 0
        bank = self.system("CENTRAL_BANK")
        if self.spendable(bank) < bonus:
            warning = (f"CENTRAL_BANK could not pay the {txmod.format_coins(bonus)} coin "
                       f"multiplier bonus for {rig_id}. Bonus skipped.")
            self.warnings = (self.warnings + [warning])[-10:]
            log.warning(warning)
            return 0
        try:
            self._send("CENTRAL_BANK", self.system("MINE_ESCROW"), bonus, f"bonus:{rig_id}")
        except SubmitError as err:
            log.warning("multiplier bonus not sent: %s", err)
            return 0
        return bonus

    def collector_cap(self, alias: str) -> int:
        return self.param("collector_cap")

    def _credit_collectors(self, payouts: dict[str, int], rig_id: str, height: int) -> int:
        """Add payouts to collectors. Returns what didn't fit (over the cap)."""
        overflow = 0
        for alias, amount in payouts.items():
            if amount <= 0:
                continue
            state = self.store.state(alias)
            room = max(0, self.collector_cap(alias) - state["collector"])
            kept = min(room, amount)
            overflow += amount - kept
            self.store.set_collector(alias, state["collector"] + kept)
            if alias in self.store.flags(rig_id):
                self.store.add_event("payout", rig_id, alias, "", kept, f"block {height}")
        return overflow

    def _owe_bank(self, amount: int) -> None:
        if amount > 0:
            self.store.set_int(OWED_KEY, self.store.get_int(OWED_KEY) + amount)

    def sweep_to_bank(self) -> None:
        """Send unclaimed coins MINE_ESCROW -> CENTRAL_BANK, as one real transfer."""
        owed = self.store.get_int(OWED_KEY)
        if owed <= 0:
            return
        try:
            self._send("MINE_ESCROW", self.system("CENTRAL_BANK"), owed, "unclaimed coins")
        except SubmitError as err:
            log.warning("unclaimed sweep waits for later: %s", err)
            return
        self.store.set_int(OWED_KEY, 0)
        self.store.add_event("unclaimed", amount=owed)

    # ---------- Collecting ----------

    def vault_capacity(self, alias: str) -> int:
        levels = self.param("vault_capacity")
        level = self.store.state(alias)["vault_level"]
        return levels[min(level, len(levels)) - 1]

    def collect(self, request: Any, pubkey: str, signature: str) -> dict[str, Any]:
        """A signed Collect request: move collector coins into the player's vault."""
        address = self.requests.check(request, pubkey, signature, self.chain.chain_id, "collect")
        player = self.player_by_address(address)
        if player is None:
            raise GameError("this address is not linked to a player. Link it on your player page.")
        alias = player["alias"]
        state = self.store.state(alias)
        if state["collector"] <= 0:
            raise GameError("your collector is empty")
        room = self.vault_capacity(alias) - self.spendable(address)
        if room <= 0:
            raise GameError("your vault is full. Spend coins or upgrade your vault first.")
        amount = min(state["collector"], room)
        try:
            txid = self._send("MINE_ESCROW", address, amount, "collect")
        except SubmitError as err:
            raise GameError(f"collect failed: {err}") from None
        self.store.mark_collected(alias, state["collector"] - amount, int(time.time()))
        self.store.add_event("collect", alias=alias, amount=amount)
        return {"alias": alias, "amount": amount, "amount_coins": txmod.format_coins(amount),
                "left": state["collector"] - amount, "txid": txid}

    # ---------- Views ----------

    def player_public(self, alias: str) -> dict[str, Any] | None:
        player = self.roster().get(alias)
        if player is None:
            return None
        state = self.store.state(alias)
        flags = []
        for rig_id, rows in self.holders_view().items():
            for row in rows:
                if row["alias"] == alias:
                    flags.append({"rig_id": rig_id, "minutes": row["minutes"],
                                  "counted": row["counted"]})
        return {"alias": alias, "crew_tag": player["crew_tag"], "vault_level": state["vault_level"],
                "flags": flags, "address": player["address"],
                "feed": self.store.events(FEED_KINDS + ("collect",), 10, alias=alias)}

    def player_private(self, alias: str) -> dict[str, Any]:
        """Only for the logged-in player (and the instructor)."""
        player = self.roster()[alias]
        state = self.store.state(alias)
        balance = self.chain.ledger.balance(player["address"]) if player["address"] else 0
        return {
            "flag_token": self.tokens.token(alias),
            "collector": state["collector"],
            "collector_coins": txmod.format_coins(state["collector"]),
            "collector_cap_coins": txmod.format_coins(self.collector_cap(alias)),
            "vault_capacity_coins": txmod.format_coins(self.vault_capacity(alias)),
            "balance_coins": txmod.format_coins(balance),
            "last_collect_at": state["last_collect_at"],
            "chain_id": self.chain.chain_id,
        }

    def escrow_check(self) -> dict[str, Any]:
        """The promise: MINE_ESCROW covers every collector (shown on the admin page)."""
        escrow = self.spendable(self.system("MINE_ESCROW"))
        owed = self.store.total_owed() + self.store.get_int(OWED_KEY)
        return {"escrow_coins": txmod.format_coins(escrow), "owed_coins": txmod.format_coins(owed),
                "ok": escrow >= owed, "warnings": list(self.warnings)}

    def after_reset(self) -> None:
        """New chain: old flag files must stop working, and old promises are gone."""
        self.tokens.rotate()
        self.links = LinkChallenges()
        self.requests = GameRequests()
        self.warnings = []
