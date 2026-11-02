"""Shared tools for tests: make a test chain and mine blocks fast."""
from __future__ import annotations

import chain
import tx as txmod
from chain import Block, Chain

START_TIME = 1_700_000_000  # a fixed clock so tests always behave the same


class Player:
    """A test person with a key and an address."""

    def __init__(self) -> None:
        self.key = txmod.new_private_key()
        self.pubkey = txmod.pubkey_hex(self.key)
        self.address = txmod.address_from_pubkey(self.pubkey)


def solve(block: Block) -> Block:
    """Try nonces until the block hash meets its target."""
    header = block.header
    for nonce in range(2**32):
        trial = header.with_nonce(nonce)
        if chain.hash_meets_target(trial.hash(), trial.bits):
            return Block(trial, block.txs)
    raise RuntimeError("no nonce found")


# Server-held system accounts, shared by all tests (keys are only test keys).
SYSTEM = {name: Player() for name in chain.SYSTEM_NAMES}


def system_addresses() -> dict[str, str]:
    return {name: p.address for name, p in SYSTEM.items()}


def new_chain(admin: Player) -> Chain:
    """A chain at the easiest difficulty, so tests mine instantly."""
    genesis = chain.make_genesis(chain.new_chain_id(), admin.address,
                                 system_addresses(), START_TIME, chain.MAX_BITS)
    return Chain(genesis)


def next_time(c: Chain) -> int:
    """A timestamp exactly one target block time after the tip."""
    return c.tip.block.header.timestamp + c.params.get("target_block_seconds")


def mine(c: Chain, to: str, txs: list | None = None, timestamp: int | None = None,
         memo: str = "") -> str:
    """Make, solve and add one block on the tip. Return TIP/SIDE/REORG."""
    if timestamp is None:
        timestamp = next_time(c)
    template = c.make_template(to, txs or [], timestamp, memo)
    return c.add_block(solve(template), now=timestamp)
