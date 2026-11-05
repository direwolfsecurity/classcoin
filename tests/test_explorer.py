"""Explorer index (follows reorgs), views, and the Node lookups."""
from __future__ import annotations

import math

import chain
import explorer
import tx as txmod
from explorer import ChainIndex
from helpers import Player, mine, new_chain, solve
from node import Node, safe_status
from tx import COIN

FEE = COIN // 100


def branch_block(c: chain.Chain, parent_hash: str, to: str, height: int,
                 timestamp: int) -> chain.Block:
    """A solved easy block on any parent."""
    coinbase = txmod.make_coinbase(to, 50 * COIN, height, "branch")
    header = chain.Header(1, bytes.fromhex(parent_hash), chain.compute_merkle([coinbase]),
                          timestamp, chain.MAX_BITS, 0)
    return solve(chain.Block(header, (coinbase,)))


def test_index_finds_txs_and_addresses() -> None:
    c = new_chain(Player())
    alice, bob = Player(), Player()
    mine(c, alice.address)
    t = txmod.make_transfer(alice.key, bob.address, 5 * COIN, FEE, 0, c.chain_id)
    mine(c, Player().address, [t])
    index = ChainIndex(c)
    places = index.find_tx(t.txid())
    assert len(places) == 1 and places[0].height == 2 and places[0].position == 1
    assert index.txs_for(bob.address) == [(2, t.txid())]
    assert len(index.txs_for(alice.address)) == 2      # coinbase in, transfer out
    assert index.txs_for(alice.address, since_height=2) == [(2, t.txid())]


def test_index_follows_a_reorg() -> None:
    c = new_chain(Player())
    t0 = c.tip.block.header.timestamp
    alice, bob, carol = Player(), Player(), Player()
    mine(c, alice.address, timestamp=t0 + 60)
    t = txmod.make_transfer(alice.key, bob.address, 5 * COIN, FEE, 0, c.chain_id)
    mine(c, Player().address, [t], timestamp=t0 + 120)
    index = ChainIndex(c)
    assert index.find_tx(t.txid())

    # A longer branch from genesis (same difficulty, so more work) takes over.
    parent = c.genesis_hash
    how = ""
    for height in (1, 2, 3):
        block = branch_block(c, parent, carol.address, height, t0 + 61 + 60 * (height - 1))
        how = c.add_block(block, now=block.header.timestamp)
        parent = block.hash_hex()
    assert how == chain.REORG

    assert index.find_tx(t.txid()) == []          # that tx left the best chain
    assert index.txs_for(bob.address) == []
    assert index.txs_for(alice.address) == []
    assert len(index.txs_for(carol.address)) == 3
    assert index.hashes == c.best


def test_found_by_shows_only_safe_rig_ids() -> None:
    c = new_chain(Player())
    assert explorer.found_by(c.block_at(0)) == "genesis"
    mine(c, Player().address, memo="rig:pi03 x:00aa11bb")
    assert explorer.found_by(c.tip.block) == "pi03"
    mine(c, Player().address, memo="rig:<b>evil</b> x:1")
    assert explorer.found_by(c.tip.block) == "solo miner"
    mine(c, Player().address, memo="solo x:1")
    assert explorer.found_by(c.tip.block) == "solo miner"


def test_find_block_by_height_and_hash() -> None:
    c = new_chain(Player())
    mine(c, Player().address)
    assert explorer.find_block(c, "1").hash == c.tip.hash
    assert explorer.find_block(c, c.tip.hash).height == 1
    assert explorer.find_block(c, "2") is None
    assert explorer.find_block(c, "not a block") is None


def test_stats_and_leaderboard_skip_server_addresses() -> None:
    admin = Player()
    c = new_chain(admin)
    alice = Player()
    mine(c, alice.address)
    mine(c, c.system_addresses["MINE_ESCROW"])
    stats = explorer.chain_stats(c)
    assert stats["height"] == 2 and stats["supply"] == 100 * COIN
    leaders = explorer.richest(c, 10)
    assert [row["address"] for row in leaders] == [alice.address]
    names = [row["name"] for row in explorer.system_accounts(c)]
    assert names == ["MINE_ESCROW", "CENTRAL_BANK", "BOUNTY_ESCROW"]


# ---------- Node lookups ----------

def test_tx_info_pending_then_confirmed(tmp_path) -> None:
    import db as dbmod
    c = new_chain(Player())
    node = Node(c, dbmod.Database(tmp_path / "chain.db"))
    alice, bob = Player(), Player()
    mine(c, alice.address)
    t = txmod.make_transfer(alice.key, bob.address, 5 * COIN, FEE, 0, c.chain_id, "lunch")
    txid = node.submit_tx(t.to_dict())
    info = node.tx_info(txid)
    assert info["status"] == "pending" and info["confirmations"] == 0
    mine(c, Player().address, node.mempool.txs())
    mine(c, Player().address)
    info = node.tx_info(txid)
    assert info["status"] == "confirmed" and info["confirmations"] == 2
    assert info["memo"] == "lunch"

    bob_view = node.address_info(bob.address)
    assert bob_view["balance"] == 5 * COIN
    assert bob_view["txs"][0]["change"] == 5 * COIN
    alice_view = node.address_info(alice.address, newest_first=True)
    assert alice_view["txs"][0]["change"] == -(5 * COIN + FEE)
    assert node.address_info("not-an-address") is None
    assert node.tx_info("zz") is None


def test_safe_status_cleans_rig_reports() -> None:
    evil = {
        "model": "<script>alert(1)</script>",
        "temp_c": math.nan,
        "khs": math.inf,
        "workers": True,
        "cores": 4,
        "paused_reason": "hot,<img src=x>,server",
    }
    clean = safe_status(evil)
    assert clean["model"] == "unknown"
    assert clean["temp_c"] is None and clean["khs"] is None and clean["workers"] is None
    assert clean["cores"] == 4
    assert clean["paused_reasons"] == ["hot", "server"]
    good = safe_status({"model": "Raspberry Pi 4 Model B Rev 1.4", "temp_c": 51.5})
    assert good["model"] == "Raspberry Pi 4 Model B Rev 1.4" and good["temp_c"] == 51.5
