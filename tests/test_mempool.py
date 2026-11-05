"""The mempool: checks txs like a block would, and cleans up after blocks."""
from __future__ import annotations

import pytest

import params
import tx as txmod
from chain import Chain
from helpers import Player, mine, new_chain, next_time, solve
from mempool import Mempool, MempoolError
from tx import COIN, Transaction

FEE = COIN // 100


@pytest.fixture
def setup() -> tuple[Chain, Mempool, Player, Player]:
    admin = Player()
    c = new_chain(admin)
    alice = Player()
    mine(c, alice.address)          # alice has 50 coins
    return c, Mempool(c), alice, admin


def pay(c: Chain, sender: Player, amount: int, nonce: int, to: str = "") -> Transaction:
    return txmod.make_transfer(sender.key, to or Player().address, amount, FEE, nonce, c.chain_id)


def mine_pool(c: Chain, pool: Mempool, to: str = "") -> None:
    """Mine the pool's txs into a block, like the stratum server does."""
    mine(c, to or Player().address, pool.txs())


def test_good_tx_waits_then_gets_mined(setup) -> None:
    c, pool, alice, _ = setup
    t = pay(c, alice, 5 * COIN, 0)
    txid = pool.add(t)
    assert pool.get(txid) is not None and len(pool) == 1
    mine_pool(c, pool)
    assert len(pool) == 0
    assert c.ledger.balance(alice.address) == 50 * COIN - 5 * COIN - FEE


def test_chain_of_nonces_in_one_block(setup) -> None:
    c, pool, alice, _ = setup
    for nonce in range(3):
        pool.add(pay(c, alice, COIN, nonce))
    assert pool.next_nonce(alice.address) == 3
    assert c.ledger.next_nonce(alice.address) == 0
    mine_pool(c, pool)
    assert c.ledger.next_nonce(alice.address) == 3


@pytest.mark.parametrize("problem", ["signature", "nonce", "money", "fee", "coinbase", "message"])
def test_bad_txs_refused(setup, problem: str) -> None:
    c, pool, alice, _ = setup
    t = pay(c, alice, COIN, 0)
    if problem == "signature":
        t = t.with_signature("00" * 64)
    elif problem == "nonce":
        t = pay(c, alice, COIN, 5)
    elif problem == "money":
        t = pay(c, alice, 500 * COIN, 0)
    elif problem == "fee":
        t = txmod.make_transfer(alice.key, Player().address, COIN, 0, 0, c.chain_id)
    elif problem == "coinbase":
        t = txmod.make_coinbase(alice.address, COIN, 5)
    else:
        # A signed MESSAGE dressed up as this tx.
        sig = txmod.sign_message(alice.key, t.canonical_bytes().decode(), c.chain_id)
        t = t.with_signature(sig)
    with pytest.raises(MempoolError):
        pool.add(t)
    assert len(pool) == 0


def test_duplicate_refused(setup) -> None:
    c, pool, alice, _ = setup
    t = pay(c, alice, COIN, 0)
    pool.add(t)
    with pytest.raises(MempoolError, match="already"):
        pool.add(t)


def test_double_spend_inside_pool_refused(setup) -> None:
    c, pool, alice, _ = setup
    pool.add(pay(c, alice, 40 * COIN, 0))
    with pytest.raises(MempoolError, match="not enough"):
        pool.add(pay(c, alice, 40 * COIN, 1))


def test_tx_made_invalid_by_a_block_is_dropped(setup) -> None:
    """Alice's tx is in our pool, but a block from elsewhere already used nonce 0."""
    c, pool, alice, _ = setup
    pool.add(pay(c, alice, COIN, 0))
    other = pay(c, alice, 2 * COIN, 0)      # same nonce, different tx
    mine(c, Player().address, [other])
    assert len(pool) == 0


def test_included_tx_not_mined_again_when_replay_lab_is_on(setup) -> None:
    """With check_tx_nonce off, an old tx is still valid. It must not stay in the pool."""
    c, pool, alice, admin = setup
    gov = txmod.make_governance(admin.key, params.changes_to_memo({"check_tx_nonce": False}),
                                0, c.chain_id)
    mine(c, Player().address, [gov])
    assert c.params.get("check_tx_nonce") is False
    t = pay(c, alice, COIN, 0)
    pool.add(t)
    mine_pool(c, pool)
    assert len(pool) == 0
    # But a student CAN replay it on purpose. That's the lab.
    pool.add(t)
    mine_pool(c, pool)
    assert c.ledger.balance(alice.address) == 50 * COIN - 2 * (COIN + FEE)


def test_pool_follows_tip_without_being_told(setup) -> None:
    c, pool, alice, _ = setup
    pool.add(pay(c, alice, COIN, 0))
    template = c.make_template(Player().address, pool.txs(), next_time(c))
    c.add_block(solve(template), now=template.header.timestamp)
    # Nobody called refresh(), but reading the pool notices the new tip.
    assert pool.txs() == []


def test_pool_size_limit(setup, monkeypatch) -> None:
    import mempool as mempool_module
    c, pool, alice, _ = setup
    monkeypatch.setattr(mempool_module, "MAX_POOL_TXS", 2)
    pool.add(pay(c, alice, COIN, 0))
    pool.add(pay(c, alice, COIN, 1))
    with pytest.raises(MempoolError, match="full"):
        pool.add(pay(c, alice, COIN, 2))
