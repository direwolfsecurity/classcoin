"""The mempool: signed transactions waiting to go into a block.

Every tx in the pool was checked against the ledger at the tip, in order,
exactly the way a block would check it. So the pool, in order, is always
a valid list of txs for the next block.

When a new block arrives, we drop the txs it included, then check the
rest again (a balance or nonce may have changed).
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import chain
import tx as txmod
from chain import Chain
from state import Ledger, PendingChange
from tx import Transaction, TxError

# Everything in the pool fits in the next block (one slot is the coinbase).
MAX_POOL_TXS = chain.MAX_BLOCK_TXS - 1
# After a new tip, look back this many blocks for txs that are now included.
LOOKBACK_BLOCKS = 50
# Fair use: one address can't fill the whole pool by itself.
MAX_PER_SENDER = 25
# A tx that waits this long without being mined is dropped. The sender can send it again.
EXPIRE_SECONDS = 3600


class MempoolError(ValueError):
    """A transaction was refused by the mempool."""


@dataclass
class PoolEntry:
    """One waiting transaction."""

    tx: Transaction
    txid: str
    added_at: int


class Mempool:
    """Transactions waiting for a miner."""

    def __init__(self, the_chain: Chain) -> None:
        self.chain = the_chain
        self.entries: list[PoolEntry] = []
        self.seen_tip = ""
        # The ledger as it would be after every pool tx. New txs are checked on it.
        self.ledger_after: Ledger = the_chain.ledger.copy()
        self.pending: list[PendingChange] = []
        self.refresh()

    # ---------- Reading ----------

    def txs(self) -> list[Transaction]:
        """Pool txs in order, ready for a block template."""
        self._follow_tip()
        result = []
        for entry in self.entries:
            result.append(entry.tx)
        return result

    def get(self, txid: str) -> PoolEntry | None:
        """Find a waiting tx by id."""
        self._follow_tip()
        for entry in self.entries:
            if entry.txid == txid:
                return entry
        return None

    def next_nonce(self, address: str) -> int:
        """The nonce to use for a NEW tx, counting txs still in the pool."""
        self._follow_tip()
        return self.ledger_after.next_nonce(address)

    def balance_after(self, address: str) -> int:
        """Coins this address will have after every waiting tx (what it can spend now)."""
        self._follow_tip()
        return self.ledger_after.balance(address)

    def __len__(self) -> int:
        self._follow_tip()
        return len(self.entries)

    # ---------- Adding ----------

    def add(self, t: Transaction) -> str:
        """Check a tx and add it to the pool. Return its txid.

        Raises MempoolError with a plain-English reason if it is refused.
        """
        self._follow_tip()
        if t.type == txmod.COINBASE:
            raise MempoolError("coinbase txs come only from miners")
        txid = t.txid()
        for entry in self.entries:
            if entry.txid == txid:
                raise MempoolError("this tx is already waiting in the mempool")
        if len(self.entries) >= MAX_POOL_TXS:
            raise MempoolError("the mempool is full, try again after the next block")
        if self._count_from(t) >= MAX_PER_SENDER:
            raise MempoolError(f"you already have {MAX_PER_SENDER} txs waiting, "
                               "wait for the next block")
        trial = self.ledger_after.copy()
        trial_pending = list(self.pending)
        try:
            trial.apply_tx(t, trial_pending)
        except TxError as err:
            raise MempoolError(str(err)) from None
        self.entries.append(PoolEntry(t, txid, int(time.time())))
        self.ledger_after = trial
        self.pending = trial_pending
        return txid

    def _count_from(self, t: Transaction) -> int:
        """How many waiting txs come from the same sender as t."""
        if t.from_pubkey == "":
            return 0
        sender = t.sender()
        count = 0
        for entry in self.entries:
            if entry.tx.from_pubkey != "" and entry.tx.sender() == sender:
                count += 1
        return count

    # ---------- After a new block ----------

    def _follow_tip(self) -> None:
        """If the chain moved (or a tx got too old), update the pool first."""
        if self.chain.tip.hash != self.seen_tip or self._has_expired():
            self.refresh()

    def _has_expired(self) -> bool:
        """True if the oldest waiting tx is too old."""
        if not self.entries:
            return False
        return time.time() - self.entries[0].added_at > EXPIRE_SECONDS

    def refresh(self) -> list[str]:
        """Drop txs that are now in blocks or no longer valid. Return dropped txids."""
        included = self._recently_included()
        old_entries = self.entries
        self.entries = []
        self.ledger_after = self.chain.ledger.copy()
        self.pending = []
        self.seen_tip = self.chain.tip.hash
        dropped = []
        oldest_allowed = time.time() - EXPIRE_SECONDS
        for entry in old_entries:
            too_old = entry.added_at < oldest_allowed
            if too_old or entry.txid in included or not self._try_keep(entry):
                dropped.append(entry.txid)
        return dropped

    def _try_keep(self, entry: PoolEntry) -> bool:
        """Check one old tx again on top of the ones we kept."""
        trial = self.ledger_after.copy()
        trial_pending = list(self.pending)
        try:
            trial.apply_tx(entry.tx, trial_pending)
        except TxError:
            return False
        self.entries.append(entry)
        self.ledger_after = trial
        self.pending = trial_pending
        return True

    def _recently_included(self) -> set[str]:
        """Txids in the newest blocks, back to the tip we saw last time.

        We must drop these even if they still look valid. With the
        check_tx_nonce lab toggle off, an included tx would otherwise be
        mined again and again by itself.
        """
        txids: set[str] = set()
        entry = self.chain.tip
        for _ in range(LOOKBACK_BLOCKS):
            if entry.hash == self.seen_tip:
                break
            for t in entry.block.txs[1:]:
                txids.add(t.txid())
            parent = self.chain.get(entry.parent)
            if parent is None:
                break
            entry = parent
        return txids
