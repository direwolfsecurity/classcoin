"""The block explorer: find blocks, txs and address history.

ChainIndex remembers where every tx and address shows up on the BEST
chain. If the best chain switches branches (a reorg), it forgets the
blocks that left and adds the new ones.

The view functions turn blocks and txs into plain dicts. The web site
and the Node API both use them, so they always agree.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import chain
import tx as txmod
from chain import Block, BlockEntry, Chain
from tx import Transaction

HASHRATE_WINDOW = 20   # estimate network speed from the last 20 blocks


@dataclass(frozen=True)
class TxPlace:
    """Where a tx sits on the best chain."""

    height: int
    position: int   # 0 = coinbase


class ChainIndex:
    """Lookups by txid and by address, for the best chain only."""

    def __init__(self, the_chain: Chain) -> None:
        self.chain = the_chain
        self.hashes: list[str] = []                     # hashes[height] = block hash
        self.tx_places: dict[str, list[TxPlace]] = {}   # txid -> places (more than 1 = replay)
        self.address_txs: dict[str, list[tuple[int, str]]] = {}  # address -> [(height, txid)]
        self.update()

    def update(self) -> None:
        """Catch up with the chain. Cheap when nothing changed."""
        best = self.chain.best
        keep = min(len(self.hashes), len(best))
        while keep > 0 and self.hashes[keep - 1] != best[keep - 1]:
            keep -= 1
        while len(self.hashes) > keep:
            self._remove_top_block()
        for height in range(len(self.hashes), len(best)):
            self._add_block(height, self.chain.block_at(height))

    def _add_block(self, height: int, block: Block) -> None:
        self.hashes.append(block.hash_hex())
        for position, t in enumerate(block.txs):
            txid = t.txid()
            self.tx_places.setdefault(txid, []).append(TxPlace(height, position))
            for address in addresses_in(t):
                self.address_txs.setdefault(address, []).append((height, txid))

    def _remove_top_block(self) -> None:
        """Forget the highest block (it left the best chain)."""
        height = len(self.hashes) - 1
        block = self.chain.entries[self.hashes[height]].block
        for t in block.txs:
            txid = t.txid()
            places = self.tx_places.get(txid, [])
            while places and places[-1].height == height:
                places.pop()
            if not places:
                self.tx_places.pop(txid, None)
            for address in addresses_in(t):
                items = self.address_txs.get(address, [])
                while items and items[-1][0] == height:
                    items.pop()
                if not items:
                    self.address_txs.pop(address, None)
        self.hashes.pop()

    def find_tx(self, txid: str) -> list[TxPlace]:
        """Every place this txid is on the best chain (oldest first)."""
        self.update()
        return list(self.tx_places.get(txid, []))

    def txs_for(self, address: str, since_height: int = 0) -> list[tuple[int, str]]:
        """(height, txid) pairs for an address, oldest first, from since_height up."""
        self.update()
        result = []
        for height, txid in self.address_txs.get(address, []):
            if height >= since_height:
                result.append((height, txid))
        return result


def addresses_in(t: Transaction) -> list[str]:
    """Addresses a tx touches: the sender and the receiver."""
    found = []
    if t.from_pubkey != "":
        found.append(t.sender())
    if t.to != "" and t.to not in found:
        found.append(t.to)
    return found


# ---------- Names for addresses ----------

# Player aliases (address -> alias), set by the Node from the roster.
# Only aliases are ever shown in public, never real names.
PLAYER_ALIASES: dict[str, str] = {}


def set_player_aliases(address_to_alias: dict[str, str]) -> None:
    PLAYER_ALIASES.clear()
    PLAYER_ALIASES.update(address_to_alias)


def server_label(the_chain: Chain, address: str) -> str:
    """'MINE_ESCROW', 'admin', ... for server addresses. '' for everyone else."""
    for name, system_address in the_chain.system_addresses.items():
        if system_address == address:
            return name
    if address == the_chain.admin_address:
        return "admin"
    return ""


def address_label(the_chain: Chain, address: str) -> str:
    """A friendly name: server account name, else the player's alias, else ''."""
    label = server_label(the_chain, address)
    if label != "":
        return label
    return PLAYER_ALIASES.get(address, "")


def found_by(block: Block) -> str:
    """Who mined a block, read from the coinbase memo.

    Rig blocks say "rig:pi03 x:...". We show only the rig id, never the
    worker name, because miners choose their worker name themselves.
    """
    memo = block.txs[0].memo
    if memo.startswith(chain.GENESIS_MEMO_PREFIX):
        return "genesis"
    first_word = memo.split(" ")[0]
    if first_word.startswith("rig:"):
        rig_id = first_word[len("rig:"):]
        if is_safe_rig_id(rig_id):
            return rig_id
    return "solo miner"


def is_safe_rig_id(text: str) -> bool:
    """Same shape as a registered rig id (letters, digits, dashes)."""
    if len(text) == 0 or len(text) > 20:
        return False
    for char in text:
        if char not in "abcdefghijklmnopqrstuvwxyz0123456789-":
            return False
    return True


# ---------- Views (plain dicts for JSON and templates) ----------

def tx_view(the_chain: Chain, t: Transaction) -> dict[str, Any]:
    """One tx as plain data, with friendly extras."""
    sender = t.sender()
    view = t.to_dict()
    view["txid"] = t.txid()
    view["from"] = sender
    view["from_label"] = address_label(the_chain, sender) if sender else ""
    view["to_label"] = address_label(the_chain, t.to) if t.to else ""
    view["amount_coins"] = txmod.format_coins(t.amount)
    view["fee_coins"] = txmod.format_coins(t.fee)
    return view


def block_summary(the_chain: Chain, entry: BlockEntry) -> dict[str, Any]:
    """Short facts about a block (for lists)."""
    block = entry.block
    coinbase = block.txs[0]
    return {
        "height": entry.height,
        "hash": entry.hash,
        "timestamp": block.header.timestamp,
        "tx_count": len(block.txs),
        "found_by": found_by(block),
        "reward": coinbase.amount,
        "reward_coins": txmod.format_coins(coinbase.amount),
        "paid_to": coinbase.to,
        "paid_to_label": address_label(the_chain, coinbase.to),
        "difficulty": chain.difficulty(block.header.bits),
    }


def block_detail(the_chain: Chain, entry: BlockEntry) -> dict[str, Any]:
    """Everything about a block, including the header and every tx."""
    view = block_summary(the_chain, entry)
    h = entry.block.header
    view["header"] = {
        "version": h.version,
        "prev_hash": h.prev_hash.hex(),
        "merkle_root": h.merkle_root.hex(),
        "timestamp": h.timestamp,
        "bits": f"{h.bits:08x}",
        "nonce": h.nonce,
    }
    view["header_hex"] = h.pack().hex()
    view["target"] = f"{chain.bits_to_target(h.bits):064x}"
    view["confirmations"] = the_chain.height - entry.height + 1
    view["on_best_chain"] = is_on_best_chain(the_chain, entry)
    next_hash = ""
    if view["on_best_chain"] and entry.height < the_chain.height:
        next_hash = the_chain.best[entry.height + 1]
    view["next_hash"] = next_hash
    txs = []
    for t in entry.block.txs:
        txs.append(tx_view(the_chain, t))
    view["txs"] = txs
    return view


def is_on_best_chain(the_chain: Chain, entry: BlockEntry) -> bool:
    """True if the block is part of the best chain (not a side branch)."""
    if entry.height > the_chain.height:
        return False
    return the_chain.best[entry.height] == entry.hash


def find_block(the_chain: Chain, height_or_hash: str) -> BlockEntry | None:
    """Look up a block by height (like '12') or by hash (64 hex chars)."""
    text = height_or_hash.strip().lower()
    if text.isdigit() and len(text) < 12:
        height = int(text)
        if height > the_chain.height:
            return None
        return the_chain.get(the_chain.best[height])
    if txmod.is_hex(text, 64):
        return the_chain.get(text)
    return None


def latest_blocks(the_chain: Chain, count: int, below_height: int | None = None) -> list[dict]:
    """Newest blocks first. below_height lets you page back through history."""
    top = the_chain.height
    if below_height is not None:
        top = min(top, below_height - 1)
    result = []
    height = top
    while height >= 0 and len(result) < count:
        entry = the_chain.get(the_chain.best[height])
        assert entry is not None
        result.append(block_summary(the_chain, entry))
        height -= 1
    return result


def network_hashrate(the_chain: Chain) -> float:
    """Estimated hashes per second: work done in recent blocks / time it took.

    For display only, so a float is fine here.
    """
    headers = the_chain.history(the_chain.tip.hash, HASHRATE_WINDOW + 1)
    if len(headers) < 2:
        return 0.0
    seconds = headers[-1].timestamp - headers[0].timestamp
    if seconds <= 0:
        return 0.0
    work = 0
    for header in headers[1:]:
        work += chain.block_work(header.bits)
    return work / seconds


def average_block_seconds(the_chain: Chain) -> float:
    """Average time between recent blocks."""
    headers = the_chain.history(the_chain.tip.hash, HASHRATE_WINDOW + 1)
    if len(headers) < 2:
        return 0.0
    return (headers[-1].timestamp - headers[0].timestamp) / (len(headers) - 1)


def params_version(the_chain: Chain) -> int:
    """How many governance txs have changed the rules on this chain."""
    txids = set()
    for change in the_chain.params.history:
        txids.add(change.txid)
    return len(txids)


def chain_stats(the_chain: Chain) -> dict[str, Any]:
    """Headline numbers for the dashboard and /v1/info."""
    ledger = the_chain.ledger
    next_reward = chain.block_subsidy(the_chain.height + 1, the_chain.params)
    return {
        "chain_id": the_chain.chain_id,
        "height": the_chain.height,
        "tip_hash": the_chain.tip.hash,
        "tip_time": the_chain.tip.block.header.timestamp,
        "difficulty": chain.difficulty(the_chain.next_bits()),
        "hashrate": network_hashrate(the_chain),
        "average_block_seconds": average_block_seconds(the_chain),
        "target_block_seconds": the_chain.params.get("target_block_seconds"),
        "block_reward": next_reward,
        "block_reward_coins": txmod.format_coins(next_reward),
        "supply": ledger.supply(),
        "supply_coins": txmod.format_coins(ledger.supply()),
        "minted": ledger.minted,
        "minted_coins": txmod.format_coins(ledger.minted),
        "burned": ledger.burned,
        "burned_coins": txmod.format_coins(ledger.burned),
        "params_version": params_version(the_chain),
    }


def system_accounts(the_chain: Chain) -> list[dict[str, Any]]:
    """Server-held addresses and their balances, so the money flow is public."""
    result = []
    for name, address in the_chain.system_addresses.items():
        balance = the_chain.ledger.balance(address)
        result.append({"name": name, "address": address, "balance": balance,
                       "balance_coins": txmod.format_coins(balance)})
    return result


def richest(the_chain: Chain, count: int) -> list[dict[str, Any]]:
    """Top balances, not counting server addresses or the admin."""
    rows = []
    for address, balance in the_chain.ledger.balances.items():
        if server_label(the_chain, address) != "":
            continue
        rows.append((balance, address))
    rows.sort(reverse=True)
    result = []
    for balance, address in rows[:count]:
        result.append({"address": address, "label": PLAYER_ALIASES.get(address, ""),
                       "balance": balance, "balance_coins": txmod.format_coins(balance)})
    return result
