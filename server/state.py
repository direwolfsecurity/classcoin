"""Balances and account nonces.

The ledger is NOT the source of truth. The blocks are.
We can always rebuild the ledger by replaying every block from genesis.

Phase 1 keeps the ledger in memory. db.py will save it later.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import params
import tx as txmod
from tx import Transaction, TxError


@dataclass
class PendingChange:
    """One governance tx's changes, waiting for the end of the block."""

    changes: dict
    txid: str


@dataclass
class Ledger:
    """Who owns what, plus the live parameters, after some block."""

    chain_id: str
    admin_address: str
    system_addresses: dict[str, str]  # name -> address, like "CENTRAL_BANK" -> "cc12..."
    height: int = -1  # -1 means "no blocks yet", genesis makes it 0
    balances: dict[str, int] = field(default_factory=dict)
    nonces: dict[str, int] = field(default_factory=dict)
    params: params.ParamSet = field(default_factory=params.ParamSet)
    minted: int = 0   # all coins ever created by coinbase
    burned: int = 0   # all coins ever destroyed by burn

    def copy(self) -> Ledger:
        """Make an independent copy, so a bad block cannot hurt the real one."""
        return Ledger(
            self.chain_id,
            self.admin_address,
            dict(self.system_addresses),
            self.height,
            dict(self.balances),
            dict(self.nonces),
            self.params.copy(),
            self.minted,
            self.burned,
        )

    def balance(self, address: str) -> int:
        """Coins owned by an address, in base units."""
        return self.balances.get(address, 0)

    def next_nonce(self, address: str) -> int:
        """The nonce this address must use for its next transaction."""
        return self.nonces.get(address, 0)

    def is_system(self, address: str) -> bool:
        """True for server-held addresses (MINE_ESCROW, CENTRAL_BANK, BOUNTY_ESCROW)."""
        return address in self.system_addresses.values()

    def supply(self) -> int:
        """Coins that exist right now."""
        return self.minted - self.burned

    # ---------- Changing balances ----------

    def _add(self, address: str, amount: int) -> None:
        """Give coins to an address."""
        self.balances[address] = self.balance(address) + amount

    def _take(self, address: str, amount: int) -> None:
        """Take coins from an address. Caller already checked the balance."""
        left = self.balance(address) - amount
        if left == 0:
            del self.balances[address]
        else:
            self.balances[address] = left

    # ---------- Checking one transaction ----------

    def _check_signature(self, tx: Transaction) -> None:
        """Transfers and burns need a good signature."""
        # LAB TOGGLE: require_signatures. False = anyone can spend anyone's coins.
        if not self.params.get("require_signatures"):
            return
        if not txmod.signature_ok(tx, self.chain_id):
            raise TxError("bad signature")

    def _check_nonce(self, tx: Transaction) -> None:
        """The nonce must be the sender's next number."""
        # LAB TOGGLE: check_tx_nonce. False = an old signed tx can be sent again.
        if not self.params.get("check_tx_nonce"):
            return
        expected = self.next_nonce(tx.sender())
        if tx.nonce != expected:
            raise TxError(f"bad nonce: expected {expected}, got {tx.nonce}")

    def _bump_nonce(self, address: str) -> None:
        """Count one more transaction from this address."""
        self.nonces[address] = self.next_nonce(address) + 1

    def _apply_spend(self, tx: Transaction) -> int:
        """Apply a transfer or burn. Return the fee."""
        self._check_signature(tx)
        self._check_nonce(tx)
        sender = tx.sender()
        # The game's own payouts (collects, bonuses, refunds) come from
        # system addresses. They pay no minimum fee.
        if tx.fee < self.params.get("min_fee") and not self.is_system(sender):
            raise TxError("fee is below min_fee")
        cost = tx.amount + tx.fee
        if self.balance(sender) < cost:
            raise TxError("not enough coins")
        self._take(sender, cost)
        self._bump_nonce(sender)
        if tx.type == txmod.TRANSFER:
            self._add(tx.to, tx.amount)
        else:
            self.burned += tx.amount
        return tx.fee

    def _apply_governance(self, tx: Transaction, pending: list[PendingChange]) -> None:
        """Check a parameter change and save it for the end of the block."""
        # Governance ALWAYS needs the admin's signature, even in lab mode.
        if tx.sender() != self.admin_address:
            raise TxError("only the admin can change parameters")
        if not txmod.signature_ok(tx, self.chain_id):
            raise TxError("bad admin signature")
        expected = self.next_nonce(tx.sender())
        if tx.nonce != expected:
            raise TxError(f"bad nonce: expected {expected}, got {tx.nonce}")
        try:
            changes = params.parse_changes(tx.memo)
            self._params_after(pending).check_changes(changes)
        except params.ParamError as err:
            raise TxError(str(err)) from None
        self._bump_nonce(tx.sender())
        pending.append(PendingChange(changes, tx.txid()))

    def _params_after(self, pending: list[PendingChange]) -> params.ParamSet:
        """Parameters as they will be after the earlier changes in this block.

        Each governance tx is checked on top of the ones before it,
        so the end result always follows every rule.
        """
        trial = self.params.copy()
        for item in pending:
            trial.values.update(item.changes)
        return trial

    def apply_tx(self, tx: Transaction, pending: list[PendingChange]) -> int:
        """Check and apply one non-coinbase transaction. Return its fee."""
        txmod.check_tx_shape(tx)
        if tx.type in (txmod.TRANSFER, txmod.BURN):
            return self._apply_spend(tx)
        if tx.type == txmod.GOVERNANCE:
            self._apply_governance(tx, pending)
            return 0
        raise TxError("coinbase is only allowed as the first transaction")

    def apply_coinbase(self, tx: Transaction, height: int, subsidy: int, fees: int) -> None:
        """Pay the block finder: new coins (subsidy) plus the fees in the block.

        Fees are old coins moving to the miner, so only the subsidy part
        counts as newly minted. If the miner claims less than the fees,
        the rest of the fees are gone forever, so we count them as burned.
        """
        txmod.check_tx_shape(tx)
        if tx.type != txmod.COINBASE:
            raise TxError("first transaction must be the coinbase")
        if tx.nonce != height:
            raise TxError("coinbase nonce must equal the block height")
        if tx.amount > subsidy + fees:
            raise TxError("coinbase pays more than reward plus fees")
        self._add(tx.to, tx.amount)
        if tx.amount >= fees:
            self.minted += tx.amount - fees
        else:
            self.burned += fees - tx.amount

    def finish_block(self, height: int, pending: list[PendingChange]) -> None:
        """End of block: parameter changes start now (for the NEXT block).

        Every change was already checked when its transaction was applied.
        """
        for item in pending:
            self.params.apply_changes(item.changes, height, item.txid)
        self.height = height
