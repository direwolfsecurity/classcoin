"""Mining blocks, balances, transfers and block validation."""
from __future__ import annotations

import dataclasses

import pytest

import chain
import tx as txmod
from chain import Block, BlockError, Chain
from helpers import SYSTEM, Player, mine, new_chain, next_time, solve, system_addresses
from tx import COIN

REWARD = 50 * COIN
FEE = COIN // 100


@pytest.fixture
def admin() -> Player:
    return Player()


@pytest.fixture
def c(admin: Player) -> Chain:
    return new_chain(admin)


def total_balances(c: Chain) -> int:
    return sum(c.ledger.balances.values())


# ---------- Genesis ----------

def test_genesis(c: Chain, admin: Player) -> None:
    assert c.height == 0
    assert c.admin_address == admin.address
    assert len(c.chain_id) == 16
    assert c.ledger.supply() == 0


def test_new_chain_id_gives_new_genesis(admin: Player) -> None:
    a = new_chain(admin)
    b = new_chain(admin)
    assert a.chain_id != b.chain_id
    assert a.genesis_hash != b.genesis_hash


def test_bad_genesis_rejected(admin: Player) -> None:
    genesis = chain.make_genesis(chain.new_chain_id(), admin.address, system_addresses(),
                                 1, chain.MAX_BITS)
    paid = txmod.make_coinbase(admin.address, 1000, 0, genesis.txs[0].memo)
    txs = (paid,) + genesis.txs[1:]
    header = dataclasses.replace(genesis.header, merkle_root=chain.compute_merkle(txs))
    with pytest.raises(BlockError):
        Chain(Block(header, txs))


def test_genesis_names_system_addresses(c: Chain) -> None:
    assert c.system_addresses == system_addresses()
    assert c.ledger.is_system(SYSTEM["CENTRAL_BANK"].address)
    assert not c.ledger.is_system(c.admin_address)


def test_genesis_without_system_addresses_rejected(admin: Player) -> None:
    genesis = chain.make_genesis(chain.new_chain_id(), admin.address, system_addresses(),
                                 1, chain.MAX_BITS)
    txs = genesis.txs[:1]
    header = dataclasses.replace(genesis.header, merkle_root=chain.compute_merkle(txs))
    with pytest.raises(BlockError, match="system"):
        Chain(Block(header, txs))


# ---------- Mining ----------

def test_mine_pays_reward(c: Chain) -> None:
    miner = Player()
    assert mine(c, miner.address) == chain.TIP
    assert c.height == 1
    assert c.ledger.balance(miner.address) == REWARD
    assert c.ledger.supply() == REWARD


def test_block_json_round_trip(c: Chain) -> None:
    mine(c, Player().address, memo="pi03")
    block = c.block_at(1)
    again = chain.block_from_dict(block.to_dict())
    assert again == block
    assert again.hash_hex() == block.hash_hex()


def test_duplicate_block_rejected(c: Chain) -> None:
    mine(c, Player().address)
    with pytest.raises(BlockError, match="already"):
        c.add_block(c.block_at(1), now=next_time(c))


def test_not_enough_work_rejected(admin: Player) -> None:
    hard_bits = chain.target_to_bits(chain.MAX_TARGET // 2**20)
    genesis = chain.make_genesis(chain.new_chain_id(), admin.address, system_addresses(),
                                 1000, hard_bits)
    c = Chain(genesis)
    template = c.make_template(Player().address, [], 1060)
    # Find a nonce that FAILS the target (almost every nonce does).
    for nonce in range(100):
        header = template.header.with_nonce(nonce)
        if not chain.hash_meets_target(header.hash(), header.bits):
            break
    with pytest.raises(BlockError, match="proof of work"):
        c.add_block(Block(header, template.txs), now=1060)


def test_unknown_parent_rejected(c: Chain) -> None:
    template = c.make_template(Player().address, [], next_time(c))
    orphan = dataclasses.replace(template.header, prev_hash=b"\x01" * 32)
    with pytest.raises(BlockError, match="unknown parent"):
        c.add_block(solve(Block(orphan, template.txs)), now=next_time(c))


def test_bad_merkle_rejected(c: Chain) -> None:
    template = c.make_template(Player().address, [], next_time(c))
    other = txmod.make_coinbase(Player().address, REWARD, 1)
    with pytest.raises(BlockError, match="merkle"):
        c.add_block(solve(Block(template.header, (other,))), now=next_time(c))


def test_coinbase_cannot_overpay(c: Chain) -> None:
    greedy = txmod.make_coinbase(Player().address, REWARD + 1, 1)
    block = build(c, (greedy,), next_time(c))
    with pytest.raises(BlockError, match="more than reward"):
        c.add_block(block, now=next_time(c))


def test_coinbase_must_be_first_and_only_once(c: Chain) -> None:
    miner = Player()
    first = txmod.make_coinbase(miner.address, REWARD, 1)
    second = txmod.make_coinbase(miner.address, REWARD, 1, "again")
    block = build(c, (first, second), next_time(c))
    with pytest.raises(BlockError, match="coinbase"):
        c.add_block(block, now=next_time(c))


def test_coinbase_nonce_must_be_height(c: Chain) -> None:
    wrong = txmod.make_coinbase(Player().address, REWARD, 5)
    with pytest.raises(BlockError, match="height"):
        c.add_block(build(c, (wrong,), next_time(c)), now=next_time(c))


def build(c: Chain, txs: tuple, timestamp: int, bits: int | None = None) -> Block:
    """Hand-make a block on the tip with any transactions we like."""
    if bits is None:
        bits = c.next_bits()
    header = chain.Header(chain.BLOCK_VERSION, bytes.fromhex(c.tip.hash),
                          chain.compute_merkle(txs), timestamp, bits, 0)
    return solve(Block(header, txs))


# ---------- Timestamps ----------

def test_future_timestamp_rejected(c: Chain) -> None:
    now = next_time(c)
    template = c.make_template(Player().address, [], now + 121)
    with pytest.raises(BlockError, match="future"):
        c.add_block(solve(template), now=now)
    template = c.make_template(Player().address, [], now + 120)
    assert c.add_block(solve(template), now=now) == chain.TIP


def test_timestamp_must_beat_median(c: Chain) -> None:
    miner = Player()
    for _ in range(11):
        mine(c, miner.address)
    times = sorted(c.block_at(h).header.timestamp for h in range(1, 12))
    median = times[5]
    coinbase = txmod.make_coinbase(miner.address, REWARD, 12)
    with pytest.raises(BlockError, match="median"):
        c.add_block(build(c, (coinbase,), median), now=median + 1000)
    # One second later than the median is fine, even if older than the tip.
    assert c.add_block(build(c, (coinbase,), median + 1), now=median + 1000) == chain.TIP


def test_wrong_bits_rejected(c: Chain) -> None:
    coinbase = txmod.make_coinbase(Player().address, REWARD, 1)
    wrong = chain.target_to_bits(chain.MAX_TARGET // 2)
    with pytest.raises(BlockError, match="difficulty"):
        c.add_block(build(c, (coinbase,), next_time(c), wrong), now=next_time(c))


# ---------- Transfers ----------

def rich_chain(c: Chain) -> Player:
    """Mine one block so a new player has 50 coins."""
    rich = Player()
    mine(c, rich.address)
    return rich


def test_transfer_with_fee(c: Chain) -> None:
    alice = rich_chain(c)
    bob, miner = Player(), Player()
    t = txmod.make_transfer(alice.key, bob.address, 10 * COIN, FEE, 0, c.chain_id, "lunch")
    mine(c, miner.address, [t])
    assert c.ledger.balance(alice.address) == REWARD - 10 * COIN - FEE
    assert c.ledger.balance(bob.address) == 10 * COIN
    assert c.ledger.balance(miner.address) == REWARD + FEE
    assert c.ledger.next_nonce(alice.address) == 1
    assert total_balances(c) == c.ledger.supply()


def test_not_enough_coins(c: Chain) -> None:
    alice = rich_chain(c)
    t = txmod.make_transfer(alice.key, Player().address, REWARD, FEE, 0, c.chain_id)
    with pytest.raises(BlockError, match="not enough coins"):
        mine(c, Player().address, [t])
    assert c.height == 1  # the bad block was not added


def test_fee_below_minimum(c: Chain) -> None:
    alice = rich_chain(c)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE - 1, 0, c.chain_id)
    with pytest.raises(BlockError, match="min_fee"):
        mine(c, Player().address, [t])


def test_system_address_pays_no_min_fee(c: Chain) -> None:
    bank = SYSTEM["CENTRAL_BANK"]
    mine(c, bank.address)  # give the bank some coins
    player = Player()
    payout = txmod.make_transfer(bank.key, player.address, 5 * COIN, 0, 0, c.chain_id)
    mine(c, Player().address, [payout])
    assert c.ledger.balance(player.address) == 5 * COIN
    # A normal player still has to pay the minimum fee.
    back = txmod.make_transfer(player.key, bank.address, COIN, 0, 0, c.chain_id)
    with pytest.raises(BlockError, match="min_fee"):
        mine(c, Player().address, [back])


def test_bad_nonce(c: Chain) -> None:
    alice = rich_chain(c)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 3, c.chain_id)
    with pytest.raises(BlockError, match="nonce"):
        mine(c, Player().address, [t])


def test_replay_blocked(c: Chain) -> None:
    alice = rich_chain(c)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 0, c.chain_id)
    mine(c, Player().address, [t])
    with pytest.raises(BlockError, match="nonce"):
        mine(c, Player().address, [t])


def test_unsigned_rejected(c: Chain) -> None:
    alice = rich_chain(c)
    thief = Player()
    forged = txmod.Transaction(txmod.TRANSFER, alice.pubkey, thief.address, COIN, FEE, 0)
    with pytest.raises(BlockError, match="signature"):
        mine(c, Player().address, [forged])


def test_signature_from_other_chain_rejected(c: Chain) -> None:
    alice = rich_chain(c)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 0, "ffffffffffffffff")
    with pytest.raises(BlockError, match="signature"):
        mine(c, Player().address, [t])


def test_two_txs_same_block_need_next_nonces(c: Chain) -> None:
    alice = rich_chain(c)
    bob = Player()
    t0 = txmod.make_transfer(alice.key, bob.address, COIN, FEE, 0, c.chain_id)
    t1 = txmod.make_transfer(alice.key, bob.address, COIN, FEE, 1, c.chain_id)
    mine(c, Player().address, [t0, t1])
    assert c.ledger.balance(bob.address) == 2 * COIN


def test_miner_cannot_spend_coinbase_in_same_block(c: Chain) -> None:
    miner = Player()
    spend = txmod.make_transfer(miner.key, Player().address, COIN, FEE, 0, c.chain_id)
    with pytest.raises(BlockError, match="not enough coins"):
        mine(c, miner.address, [spend])


def test_burn_reduces_supply(c: Chain) -> None:
    alice = rich_chain(c)
    miner = Player()
    b = txmod.make_burn(alice.key, 5 * COIN, FEE, 0, c.chain_id, "vault L2")
    mine(c, miner.address, [b])
    assert c.ledger.burned == 5 * COIN
    assert c.ledger.supply() == 2 * REWARD - 5 * COIN
    assert total_balances(c) == c.ledger.supply()


def test_unclaimed_fees_count_as_burned(c: Chain) -> None:
    alice = rich_chain(c)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 0, c.chain_id)
    shy = txmod.make_coinbase(Player().address, 0, 2)  # claims nothing, not even the fee
    c.add_block(build(c, (shy, t), next_time(c)), now=next_time(c))
    assert c.ledger.burned == FEE  # the fee left alice but went to nobody
    assert total_balances(c) == c.ledger.supply()


def test_failed_block_leaves_ledger_unchanged(c: Chain) -> None:
    alice = rich_chain(c)
    bob = Player()
    good = txmod.make_transfer(alice.key, bob.address, COIN, FEE, 0, c.chain_id)
    bad = txmod.make_transfer(alice.key, bob.address, 999 * COIN, FEE, 1, c.chain_id)
    with pytest.raises(BlockError):
        mine(c, Player().address, [good, bad])
    assert c.ledger.balance(bob.address) == 0
    assert c.ledger.next_nonce(alice.address) == 0


def test_duplicate_tx_in_block_rejected(c: Chain) -> None:
    alice = rich_chain(c)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 0, c.chain_id)
    coinbase = txmod.make_coinbase(Player().address, REWARD + 2 * FEE, 2)
    with pytest.raises(BlockError, match="twice"):
        c.add_block(build(c, (coinbase, t, t), next_time(c)), now=next_time(c))
