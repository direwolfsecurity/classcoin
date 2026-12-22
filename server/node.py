"""The Node: one object that holds the chain and everything around it.

classcoind makes one Node. The pool, the web site and the Node API all
use it. Everything runs in ONE asyncio event loop (one thread), so only
one piece of code touches the chain at a time. No locks needed.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

import chain
import explorer
import params
import tx as txmod
from chain import Block, Chain
from db import Database
from explorer import ChainIndex
from mempool import Mempool, MempoolError
from skin import Skin
from tx import TxError

log = logging.getLogger("node")

MAX_LIVE_CLIENTS = 200      # most browsers watching live updates at once
CLOSE_EVENT = "close"       # tells a live stream to end (server shutting down)
RECENT_CHANGES_SHOWN = 5    # rule changes listed on the dashboard
LIVE_QUEUE_SIZE = 50        # events waiting for one slow browser


class SubmitError(ValueError):
    """A submitted tx was refused. The message says why, in plain English."""


class LiveFeed:
    """Sends events (new block, new tx, ...) to every browser that listens.

    Each listener gets its own queue. If a browser is too slow and its
    queue fills up, it misses events. It never slows down the node.
    """

    def __init__(self) -> None:
        self.queues: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue | None:
        """Start listening. None if too many browsers are already listening."""
        if len(self.queues) >= MAX_LIVE_CLIENTS:
            return None
        queue: asyncio.Queue = asyncio.Queue(maxsize=LIVE_QUEUE_SIZE)
        self.queues.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.queues.discard(queue)

    def close_all(self) -> None:
        """Shutting down: tell every stream to end, so nothing is cut off mid-way."""
        for queue in list(self.queues):
            if queue.full():
                queue.get_nowait()       # make room for the goodbye
            queue.put_nowait((CLOSE_EVENT, {}))

    def publish(self, event: str, data: dict[str, Any]) -> None:
        """Send one event to every listener. Never waits."""
        for queue in list(self.queues):
            if not queue.full():
                queue.put_nowait((event, data))


class Node:
    """The chain, the database, the mempool, the index and the live feed."""

    def __init__(self, the_chain: Chain, database: Database, coin_name: str = "ClassCoin",
                 skin: Skin | None = None) -> None:
        self.chain = the_chain
        self.db = database
        self.skin = skin if skin is not None else Skin()
        self.coin_name = coin_name if skin is None else skin.resource
        self.mempool = Mempool(the_chain)
        self.index = ChainIndex(the_chain)
        self.feed = LiveFeed()
        self.pool: Any = None   # the StratumServer, set by classcoind
        self.game: Any = None   # the Game (game/economy.py), set by classcoind
        self.alias_to_address: dict[str, str] = {}
        self.load_aliases()

    # ---------- Aliases (from the roster) ----------

    def load_aliases(self) -> None:
        """Read player aliases from the database. Call again after the roster changes."""
        self.alias_to_address = {}
        address_to_alias = {}
        for player in self.db.all_players():
            if player["address"] != "":
                self.alias_to_address[player["alias"]] = player["address"]
                address_to_alias[player["address"]] = player["alias"]
        explorer.set_player_aliases(address_to_alias)

    def resolve(self, address_or_alias: str) -> str | None:
        """An address for this text: it IS an address, or it is a player's alias."""
        text = address_or_alias.strip().lower()
        if txmod.is_address(text):
            return text
        return self.alias_to_address.get(text)

    # ---------- Reset and restore ----------

    def replace_chain(self, new_chain: Chain) -> None:
        """Switch everything to a different chain (after a reset or a restore)."""
        self.chain = new_chain
        self.mempool = Mempool(new_chain)
        self.index = ChainIndex(new_chain)
        if self.pool is not None:
            self.pool.replace_chain(new_chain)
        self.feed.publish("reset", {"chain_id": new_chain.chain_id})
        self.publish_dashboard()

    # ---------- Transactions ----------

    def submit_tx(self, data: Any) -> str:
        """Check a signed tx (as JSON data) and put it in the mempool. Return its txid."""
        try:
            t = txmod.tx_from_dict(data)
            txid = self.mempool.add(t)
        except (TxError, MempoolError) as err:
            raise SubmitError(str(err)) from None
        log.info("New tx %s... (%s, %s coins) is waiting in the mempool.",
                 txid[:12], t.type, txmod.format_coins(t.amount))
        self.feed.publish("tx", {"txid": txid, "type": t.type, "amount": t.amount})
        self.publish_dashboard()
        return txid

    # ---------- Blocks ----------

    def block_added(self, block: Block, how: str) -> None:
        """Called after the pool adds a block to the chain."""
        if how == chain.SIDE:
            return   # a side branch changes nothing we show
        self.mempool.refresh()
        self.index.update()
        entry = self.chain.get(block.hash_hex())
        if entry is None:
            return
        summary = explorer.block_summary(self.chain, entry)
        summary["how"] = how
        if self.game is not None:
            try:
                self.game.on_block(block, entry.height)
            except Exception:
                log.exception("game payout failed for block %d", entry.height)
        self.feed.publish("block", summary)
        self.announce_rule_changes(block)
        self.publish_dashboard()

    def announce_rule_changes(self, block: Block) -> None:
        """A governance tx in this block? Tell the projector and the log."""
        for t in block.txs[1:]:
            if t.type != txmod.GOVERNANCE:
                continue
            try:
                changes = params.parse_changes(t.memo)
            except params.ParamError:
                continue
            parts = []
            for name, value in changes.items():
                parts.append(f"{name} = {params.show_value(name, value, self.skin.unit)}")
            text = "RULE CHANGE: " + ", ".join(parts)
            log.info("%s (starts with the next block)", text)
            self.feed.publish("announce", {"text": text})

    def publish_dashboard(self) -> None:
        """Push fresh dashboard numbers to every live browser (if any are watching)."""
        if len(self.feed.queues) == 0:
            return
        self.feed.publish("dashboard", self.dashboard())

    # ---------- Lookups (used by the web site AND the Node API) ----------

    def tx_info(self, txid: str) -> dict[str, Any] | None:
        """A tx by id: confirmed on the best chain, or waiting in the mempool."""
        txid = txid.strip().lower()
        if not txmod.is_hex(txid, 64):
            return None
        places = self.index.find_tx(txid)
        if places:
            newest = places[-1]
            block = self.chain.block_at(newest.height)
            view = explorer.tx_view(self.chain, block.txs[newest.position])
            view["status"] = "confirmed"
            view["height"] = newest.height
            view["block_hash"] = self.chain.best[newest.height]
            view["timestamp"] = block.header.timestamp
            view["confirmations"] = self.chain.height - newest.height + 1
            heights = []
            for place in places:
                heights.append(place.height)
            view["heights"] = heights   # more than one = the same tx was replayed
            return view
        waiting = self.mempool.get(txid)
        if waiting is None:
            return None
        view = explorer.tx_view(self.chain, waiting.tx)
        view["status"] = "pending"
        view["height"] = None
        view["block_hash"] = None
        view["timestamp"] = waiting.added_at
        view["confirmations"] = 0
        view["heights"] = []
        return view

    def address_info(self, address: str, since_height: int = 0, limit: int = 500,
                     newest_first: bool = False) -> dict[str, Any] | None:
        """Balance, nonce and history for an address or alias. None if neither.

        History is oldest first, the first `limit` txs from since_height.
        With newest_first, it is the newest `limit` txs, newest first.
        """
        found = self.resolve(address)
        if found is None:
            return None
        address = found
        ledger = self.chain.ledger
        pairs = self.index.txs_for(address, since_height)
        truncated = len(pairs) > limit
        if newest_first:
            pairs = list(reversed(pairs[-limit:]))
        else:
            pairs = pairs[:limit]
        txs = []
        for height, txid in pairs:
            txs.append(self._history_row(address, height, txid))
        balance = ledger.balance(address)
        return {
            "address": address,
            "label": explorer.address_label(self.chain, address),
            "balance": balance,
            "balance_coins": txmod.format_coins(balance),
            "nonce": ledger.next_nonce(address),
            "pending_nonce": self.mempool.next_nonce(address),
            "txs": txs,
            "truncated": truncated,
        }

    def _history_row(self, address: str, height: int, txid: str) -> dict[str, Any]:
        """One line of an address's history: the tx, plus coins in or out."""
        block = self.chain.block_at(height)
        t = None
        for candidate in block.txs:
            if candidate.txid() == txid:
                t = candidate
                break
        assert t is not None
        view = explorer.tx_view(self.chain, t)
        view["height"] = height
        view["block_hash"] = self.chain.best[height]
        # A client that saw this tx before should check block_hash again.
        # If it changed or the tx is gone, a reorg removed it.
        view["confirmations"] = self.chain.height - height + 1
        view["timestamp"] = block.header.timestamp
        change = 0
        if t.to == address:
            change += t.amount
        if t.from_pubkey != "" and t.sender() == address:
            change -= t.amount + t.fee
        view["change"] = change
        view["change_coins"] = txmod.format_coins(change)
        return view

    def mempool_view(self) -> list[dict[str, Any]]:
        """Every waiting tx, oldest first."""
        self.mempool.txs()   # catch up with the newest block first
        result = []
        for entry in self.mempool.entries:
            view = explorer.tx_view(self.chain, entry.tx)
            view["added_at"] = entry.added_at
            result.append(view)
        return result

    # ---------- Rigs (for the rig map) ----------

    def rig_map(self) -> list[dict[str, Any]]:
        """Every registered rig: online or not, speed, temperature, recent blocks."""
        if self.pool is None:
            return []
        recent = self._recent_blocks_by_rig(100)
        holders = self.game.holders_view() if self.game is not None else {}
        live = self._live_status_by_rig()
        result = []
        for rig_id in sorted(self.pool.rigs):
            rig = self.pool.rigs[rig_id]
            status = live.get(rig_id)
            last_seen = int(time.time()) if status is not None else 0
            if status is None:
                report = self.db.rig_report(rig_id)
                if report is not None:
                    status = report["status"]
                    last_seen = report["status_at"]
            row = {
                "rig_id": rig_id,
                "class": rig.rig_class,
                "city_system": rig.city_system,
                "online": rig_id in live,
                "paused_by_server": rig.paused or rig.health_paused or self.pool.network_paused,
                "last_seen": last_seen,
                "blocks_recent": recent.get(rig_id, 0),
            }
            row.update(safe_status(status or {}))
            row["holders"] = holders.get(rig_id, [])
            result.append(row)
        return result

    def _live_status_by_rig(self) -> dict[str, dict]:
        """Latest status from each connected rig."""
        found: dict[str, dict] = {}
        for session in self.pool.sessions:
            if session.rig is not None:
                found[session.rig.rig_id] = session.status
        return found

    def _recent_blocks_by_rig(self, count: int) -> dict[str, int]:
        """How many of the last `count` blocks each rig found."""
        counts: dict[str, int] = {}
        height = self.chain.height
        while height > 0 and height > self.chain.height - count:
            rig_id = explorer.found_by(self.chain.block_at(height))
            counts[rig_id] = counts.get(rig_id, 0) + 1
            height -= 1
        return counts

    # ---------- Dashboard ----------

    def dashboard(self) -> dict[str, Any]:
        """Everything the projector page shows, in one call."""
        return {
            "coin_name": self.coin_name,
            "skin": self.skin.words(),
            "stats": explorer.chain_stats(self.chain),
            "network_paused": self.pool is not None and self.pool.network_paused,
            "mempool_count": len(self.mempool),
            "blocks": explorer.latest_blocks(self.chain, 10),
            "rigs": self.rig_map(),
            "leaderboard": explorer.richest(self.chain, 10),
            "system_accounts": explorer.system_accounts(self.chain),
            "happening": self.happening_now(),
            "feed": self.game.feed_view() if self.game is not None else [],
            "recent_changes": self.recent_rule_changes(),
        }

    def happening_now(self) -> list[dict[str, Any]]:
        """Scheduled events running right now, like GOLD RUSH until 13:15."""
        result = []
        for item in self.db.schedules(("active",)):
            parts = []
            for name, value in item["changes"].items():
                parts.append(f"{name} = {params.show_value(name, value, self.skin.unit)}")
            result.append({"note": item["note"] or "Scheduled change",
                           "changes": ", ".join(parts), "end_at": item["end_at"]})
        return result

    def recent_rule_changes(self) -> list[dict[str, Any]]:
        """The last few param changes on the chain, newest first."""
        result = []
        for change in reversed(self.chain.params.history[-RECENT_CHANGES_SHOWN:]):
            unit = self.skin.unit
            result.append({"height": change.height, "name": change.name,
                           "old": params.show_value(change.name, change.old_value, unit),
                           "new": params.show_value(change.name, change.new_value, unit)})
        return result


# ---------- Cleaning what rigs report ----------
# Students who break into a rig control what its miner sends. These
# values are shown on the projector, so we only show safe, known shapes.

KNOWN_PAUSE_REASONS = ("offline", "server", "hot")


def safe_number(value: Any, lowest: float, highest: float) -> float | None:
    """A real number in range, or None. Stops NaN, infinity and silly values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < lowest or value > highest:
        return None
    return value


def safe_model(value: Any) -> str:
    """Only show model names that look like a real Raspberry Pi."""
    if not isinstance(value, str) or not value.startswith("Raspberry Pi"):
        return "unknown"
    text = ""
    for char in value[:40]:
        if char.isascii() and (char.isalnum() or char in " .-"):
            text += char
    return text


def safe_pause_reasons(value: Any) -> list[str]:
    """Only the pause reasons the real miner uses."""
    if not isinstance(value, str):
        return []
    reasons = []
    for word in value.split(","):
        if word in KNOWN_PAUSE_REASONS and word not in reasons:
            reasons.append(word)
    return reasons


def safe_status(status: dict) -> dict[str, Any]:
    """The rig.status fields we show, cleaned."""
    return {
        "model": safe_model(status.get("model")),
        "os_bits": safe_number(status.get("os_bits"), 32, 64),
        "cores": safe_number(status.get("cores"), 1, 256),
        "workers": safe_number(status.get("workers"), 0, 256),
        "temp_c": safe_number(status.get("temp_c"), -40, 150),
        "khs": safe_number(status.get("khs"), 0, 10**9),
        "paused_reasons": safe_pause_reasons(status.get("paused_reason")),
    }
