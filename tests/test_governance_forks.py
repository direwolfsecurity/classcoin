"""Governance transactions, lab toggles and fork choice by work."""
from __future__ import annotations

import pytest

import chain
import params
import tx as txmod
from chain import BlockError, Chain
from helpers import Player, mine, new_chain, solve
from tx import COIN

FEE = COIN // 100


@pytest.fixture
def admin() -> Player:
    return Player()


@pytest.fixture
def c(admin: Player) -> Chain:
    return new_chain(admin)


def gov(c: Chain, admin: Player, changes: dict, nonce: int | None = None) -> txmod.Transaction:
    """A signed governance tx. nonce defaults to the admin's next nonce."""
    if nonce is None:
        nonce = c.ledger.next_nonce(admin.address)
    return txmod.make_governance(admin.key, params.changes_to_memo(changes),
                                 nonce, c.chain_id)


# ---------- Governance ----------

def test_change_applies_to_next_block_only(c: Chain, admin: Player) -> None:
    miner = Player()
    mine(c, miner.address, [gov(c, admin, {"block_reward": 100 * COIN})])
    assert c.ledger.balance(miner.address) == 50 * COIN  # this block: old reward
    assert c.params.get("block_reward") == 100 * COIN
    mine(c, miner.address)
    assert c.ledger.balance(miner.address) == 150 * COIN  # next block: new reward
    change = c.params.history[-1]
    assert change.height == 1 and change.name == "block_reward"


def test_template_uses_new_reward(c: Chain, admin: Player) -> None:
    mine(c, Player().address, [gov(c, admin, {"block_reward": 7 * COIN})])
    template = c.make_template(Player().address, [], 0)
    assert template.txs[0].amount == 7 * COIN


def test_only_admin_can_govern(c: Chain) -> None:
    mallory = Player()
    t = txmod.make_governance(mallory.key, '{"block_reward":999}', 0, c.chain_id)
    with pytest.raises(BlockError, match="admin"):
        mine(c, mallory.address, [t])


def test_governance_needs_signature_even_in_lab_mode(c: Chain, admin: Player) -> None:
    mine(c, Player().address, [gov(c, admin, {"require_signatures": False})])
    unsigned = gov(c, admin, {"block_reward": 1}).with_signature("")
    with pytest.raises(BlockError, match="signature"):
        mine(c, Player().address, [unsigned])


def test_bad_param_values_rejected(c: Chain, admin: Player) -> None:
    for name, value in [("block_reward", -1), ("no_such_param", 1),
                        ("temp_resume_c", 79), ("split_mode", "lottery")]:
        with pytest.raises(BlockError):
            mine(c, Player().address, [gov(c, admin, {name: value})])


def test_one_tx_changes_many_params(c: Chain, admin: Player) -> None:
    mine(c, Player().address, [gov(c, admin, {"temp_pause_c": 72, "temp_resume_c": 65,
                                              "block_reward": 20 * COIN})])
    assert c.params.get("temp_pause_c") == 72
    assert c.params.get("temp_resume_c") == 65
    assert c.params.get("block_reward") == 20 * COIN
    names = [change.name for change in c.params.history]
    assert sorted(names) == ["block_reward", "temp_pause_c", "temp_resume_c"]


def test_linked_rule_checked_per_tx(c: Chain, admin: Player) -> None:
    # Resume (70) must be lower than pause (70): this one tx breaks the rule.
    with pytest.raises(BlockError, match="temp_resume_c"):
        mine(c, Player().address, [gov(c, admin, {"temp_pause_c": 70, "temp_resume_c": 70})])


def test_second_tx_checked_on_top_of_first(c: Chain, admin: Player) -> None:
    # Each tx alone is fine, but the second breaks the rule after the first.
    first = gov(c, admin, {"temp_pause_c": 70})
    second = gov(c, admin, {"temp_resume_c": 70}, nonce=1)
    with pytest.raises(BlockError, match="temp_resume_c"):
        mine(c, Player().address, [first, second])


def test_bad_memo_shapes_rejected(c: Chain, admin: Player) -> None:
    for memo in ('64', '[]', '{}', 'not json', '{"check_tx_nonce":true,"check_tx_nonce":false}'):
        t = txmod.make_governance(admin.key, memo, 0, c.chain_id)
        with pytest.raises(BlockError):
            mine(c, Player().address, [t])


def test_governance_replay_blocked(c: Chain, admin: Player) -> None:
    t = gov(c, admin, {"block_reward": 10 * COIN})
    mine(c, Player().address, [t])
    with pytest.raises(BlockError, match="nonce"):
        mine(c, Player().address, [t])


def test_linked_params_change_together(c: Chain, admin: Player) -> None:
    # 20 vault levels: both lists must change in ONE tx,
    # because each one alone would not match the other.
    caps = [i * 1000 * COIN for i in range(1, 21)]
    costs = [i * 100 * COIN for i in range(20)]
    t = gov(c, admin, {"vault_capacity": caps, "vault_upgrade_cost": costs})
    assert len(t.memo) <= txmod.GOVERNANCE_MEMO_MAX
    mine(c, Player().address, [t])
    assert c.params.get("vault_capacity") == caps
    assert c.params.get("vault_upgrade_cost") == costs


def test_linked_params_alone_rejected(c: Chain, admin: Player) -> None:
    costs = [i * 100 * COIN for i in range(20)]
    with pytest.raises(BlockError, match="same number of levels"):
        mine(c, Player().address, [gov(c, admin, {"vault_upgrade_cost": costs})])


def test_difficulty_override_on_chain(c: Chain, admin: Player) -> None:
    mine(c, Player().address, [gov(c, admin, {"difficulty_override": 64})])
    assert c.next_bits() == chain.target_to_bits(chain.MAX_TARGET // 64)
    mine(c, Player().address)
    assert c.tip.block.header.bits == chain.target_to_bits(chain.MAX_TARGET // 64)


def test_halving(c: Chain, admin: Player) -> None:
    mine(c, Player().address, [gov(c, admin, {"halving_interval": 3})])
    miner = Player()
    mine(c, miner.address)  # height 2: full reward
    mine(c, miner.address)  # height 3: half
    assert c.ledger.balance(miner.address) == 50 * COIN + 25 * COIN


# ---------- Lab toggles ----------

def test_lab_unsigned_transfers(c: Chain, admin: Player) -> None:
    alice = Player()
    mine(c, alice.address, [gov(c, admin, {"require_signatures": False})])
    thief = Player()
    forged = txmod.Transaction(txmod.TRANSFER, alice.pubkey, thief.address, COIN, FEE, 0)
    mine(c, thief.address, [forged])
    assert c.ledger.balance(thief.address) == 50 * COIN + COIN + FEE


def test_lab_replay(c: Chain, admin: Player) -> None:
    alice = Player()
    mine(c, alice.address, [gov(c, admin, {"check_tx_nonce": False})])
    bob = Player()
    t = txmod.make_transfer(alice.key, bob.address, COIN, FEE, 0, c.chain_id)
    mine(c, Player().address, [t])
    mine(c, Player().address, [t])  # same signed tx again!
    assert c.ledger.balance(bob.address) == 2 * COIN


# ---------- Fork choice ----------

def test_side_branch_with_less_work(c: Chain) -> None:
    a, b = Player(), Player()
    t0 = c.tip.block.header.timestamp
    mine(c, a.address, timestamp=t0 + 60)
    mine(c, a.address, timestamp=t0 + 120)
    # A competing block on genesis: less total work, so it stays on the side.
    side = branch_block(c, c.genesis_hash, b.address, 1, t0 + 61, chain.MAX_BITS)
    assert c.add_block(side, now=t0 + 61) == chain.SIDE
    assert c.height == 2
    assert c.ledger.balance(b.address) == 0


def branch_block(c: Chain, parent_hash: str, to: str, height: int,
                 timestamp: int, bits: int, txs: tuple = ()) -> chain.Block:
    """Make a solved block on any parent, not just the tip."""
    fees = sum(t.fee for t in txs)
    coinbase = txmod.make_coinbase(to, 50 * COIN + fees, height, "branch")
    all_txs = (coinbase,) + txs
    header = chain.Header(1, bytes.fromhex(parent_hash), chain.compute_merkle(all_txs),
                          timestamp, bits, 0)
    return solve(chain.Block(header, all_txs))


def test_most_work_wins_not_longest(c: Chain, admin: Player) -> None:
    """Branch A: 3 easy blocks. Branch B: 2 blocks, but one is 64x harder."""
    a, b = Player(), Player()
    t0 = c.tip.block.header.timestamp
    # Branch A (becomes best first).
    for i in range(3):
        mine(c, a.address, timestamp=t0 + 60 * (i + 1))
    assert c.height == 3
    a_tip = c.tip.hash
    # Branch B: block 1 has a governance tx setting difficulty 64.
    g = gov(c, admin, {"difficulty_override": 64})
    b1 = branch_block(c, c.genesis_hash, b.address, 1, t0 + 61, chain.MAX_BITS, (g,))
    assert c.add_block(b1, now=t0 + 61) == chain.SIDE
    hard = chain.target_to_bits(chain.MAX_TARGET // 64)
    b2 = branch_block(c, b1.hash_hex(), b.address, 2, t0 + 121, hard)
    # Branch B is shorter (height 2 vs 3) but has more total work.
    assert c.add_block(b2, now=t0 + 121) == chain.REORG
    assert c.height == 2
    assert c.tip.hash == b2.hash_hex()
    assert c.ledger.balance(b.address) == 100 * COIN
    assert c.ledger.balance(a.address) == 0
    assert c.params.get("difficulty_override") == 64
    assert c.get(a_tip).total_work < c.tip.total_work


def test_reorg_to_invalid_branch_keeps_old_tip(c: Chain) -> None:
    a, b = Player(), Player()
    t0 = c.tip.block.header.timestamp
    mine(c, a.address, timestamp=t0 + 60)
    old_tip = c.tip.hash
    # Branch: a valid block, then one that spends coins nobody has.
    b1 = branch_block(c, c.genesis_hash, b.address, 1, t0 + 61, chain.MAX_BITS)
    assert c.add_block(b1, now=t0 + 61) == chain.SIDE
    bad = txmod.make_transfer(Player().key, b.address, COIN, FEE, 0, c.chain_id)
    b2 = branch_block(c, b1.hash_hex(), b.address, 2, t0 + 121, chain.MAX_BITS, (bad,))
    with pytest.raises(BlockError, match="not enough coins"):
        c.add_block(b2, now=t0 + 121)
    assert c.tip.hash == old_tip
    assert c.ledger.balance(a.address) == 50 * COIN
    # Children of the invalid block are refused right away.
    b3 = branch_block(c, b2.hash_hex(), b.address, 3, t0 + 181, chain.MAX_BITS)
    with pytest.raises(BlockError, match="invalid"):
        c.add_block(b3, now=t0 + 181)


def test_equal_work_keeps_first_seen(c: Chain) -> None:
    a, b = Player(), Player()
    t0 = c.tip.block.header.timestamp
    mine(c, a.address, timestamp=t0 + 60)
    first = c.tip.hash
    b1 = branch_block(c, c.genesis_hash, b.address, 1, t0 + 61, chain.MAX_BITS)
    assert c.add_block(b1, now=t0 + 61) == chain.SIDE
    assert c.tip.hash == first


def test_ledger_matches_full_replay(c: Chain, admin: Player) -> None:
    """The ledger must equal a fresh replay of every block from genesis."""
    alice = Player()
    mine(c, alice.address, [gov(c, admin, {"min_fee": 0})])
    t = txmod.make_transfer(alice.key, Player().address, 3 * COIN, 0, 0, c.chain_id)
    mine(c, alice.address, [t])
    fresh = Chain(c.block_at(0))
    for h in range(1, c.height + 1):
        block = c.block_at(h)
        fresh.add_block(block, now=block.header.timestamp)
    assert fresh.ledger.balances == c.ledger.balances
    assert fresh.ledger.nonces == c.ledger.nonces
    assert fresh.params.values == c.params.values
