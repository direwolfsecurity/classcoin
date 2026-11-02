"""Bits, header layout, hashing and merkle roots."""
from __future__ import annotations

import hashlib

import pytest

import chain
from chain import BlockError, Header


# ---------- bits <-> target ----------

def test_bitcoin_difficulty_one() -> None:
    # Bitcoin's famous difficulty-1 target.
    assert chain.bits_to_target(0x1D00FFFF) == 0xFFFF * 256 ** (0x1D - 3)


@pytest.mark.parametrize("bits, target", [
    (0x01003456, 0x00),
    (0x01123456, 0x12),
    (0x02008000, 0x80),
    (0x05009234, 0x92340000),
    (0x04123456, 0x12345600),
    (0x20123456, 0x1234560000000000000000000000000000000000000000000000000000000000),
])
def test_bits_to_target_vectors(bits: int, target: int) -> None:
    # Test vectors from Bitcoin Core (arith_uint256 tests).
    assert chain.bits_to_target(bits) == target


@pytest.mark.parametrize("target, bits", [
    (0x12, 0x01120000),
    (0x80, 0x02008000),          # top bit set -> one more byte
    (0x92340000, 0x05009234),
    (0x12345600, 0x04123456),
    (0xFFFF * 256 ** 26, 0x1D00FFFF),
    (0, 0),
])
def test_target_to_bits_vectors(target: int, bits: int) -> None:
    assert chain.target_to_bits(target) == bits


def test_negative_bits_rejected() -> None:
    with pytest.raises(BlockError):
        chain.bits_to_target(0x04923456)


def test_too_big_bits_rejected() -> None:
    with pytest.raises(BlockError):
        chain.bits_to_target(0xFF123456)


def test_round_trip_loses_only_low_digits() -> None:
    target = 0x00000000FFFF1234567890ABCDEF0000000000000000000000000000000000
    bits = chain.target_to_bits(target)
    back = chain.bits_to_target(bits)
    assert back <= target
    assert chain.target_to_bits(back) == bits


def test_max_target_and_friendly_difficulty() -> None:
    assert chain.MAX_TARGET == 0x7FFFFF << (8 * 29)
    assert chain.difficulty(chain.MAX_BITS) == 1.0
    harder = chain.target_to_bits(chain.MAX_TARGET // 1000)
    assert 999 < chain.difficulty(harder) < 1001


def test_more_difficulty_means_more_work() -> None:
    easy = chain.block_work(chain.MAX_BITS)
    hard = chain.block_work(chain.target_to_bits(chain.MAX_TARGET // 100))
    assert hard > easy * 90


# ---------- header ----------

def make_header() -> Header:
    return Header(1, bytes(range(32)), bytes(range(32, 64)), 1_700_000_000, 0x1D00FFFF, 42)


def test_header_is_80_bytes_big_endian() -> None:
    raw = make_header().pack()
    assert len(raw) == 80
    assert raw[0:4] == b"\x00\x00\x00\x01"           # version
    assert raw[4:36] == bytes(range(32))              # prev_hash
    assert raw[36:68] == bytes(range(32, 64))         # merkle_root
    assert raw[68:72] == (1_700_000_000).to_bytes(4, "big")
    assert raw[72:76] == b"\x1d\x00\xff\xff"          # bits
    assert raw[76:80] == b"\x00\x00\x00\x2a"          # nonce


def test_header_round_trip() -> None:
    header = make_header()
    assert chain.unpack_header(header.pack()) == header


def test_prefix_is_first_76_bytes() -> None:
    header = make_header()
    assert header.prefix() == header.pack()[:76]


def test_block_hash_is_double_sha256() -> None:
    header = make_header()
    once = hashlib.sha256(header.pack()).digest()
    assert header.hash() == hashlib.sha256(once).digest()


def test_midstate_trick_gives_same_hash() -> None:
    # The Pi miner hashes the first 64 bytes once, then copies it per nonce.
    header = make_header()
    raw = header.pack()
    mid = hashlib.sha256(raw[:64])
    inner = mid.copy()
    inner.update(raw[64:])
    assert hashlib.sha256(inner.digest()).digest() == header.hash()


def test_header_rejects_bad_numbers() -> None:
    with pytest.raises(BlockError):
        Header(1, bytes(32), bytes(32), 2**32, 0, 0)
    with pytest.raises(BlockError):
        Header(1, bytes(31), bytes(32), 0, 0, 0)


def test_hash_meets_target() -> None:
    assert chain.hash_meets_target(bytes(32), 0x1D00FFFF)
    assert not chain.hash_meets_target(b"\xff" * 32, 0x1D00FFFF)


# ---------- merkle ----------

def h(n: int) -> bytes:
    return bytes([n]) * 32


def test_merkle_one_tx_is_its_txid() -> None:
    assert chain.merkle_root([h(1)]) == h(1)


def test_merkle_two() -> None:
    assert chain.merkle_root([h(1), h(2)]) == chain.sha256d(h(1) + h(2))


def test_merkle_three_duplicates_last() -> None:
    left = chain.sha256d(h(1) + h(2))
    right = chain.sha256d(h(3) + h(3))
    assert chain.merkle_root([h(1), h(2), h(3)]) == chain.sha256d(left + right)


def test_merkle_order_matters() -> None:
    assert chain.merkle_root([h(1), h(2)]) != chain.merkle_root([h(2), h(1)])


def test_merkle_empty_rejected() -> None:
    with pytest.raises(BlockError):
        chain.merkle_root([])
