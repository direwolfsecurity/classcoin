"""Transactions, signatures, addresses and coin amounts."""
from __future__ import annotations

import hashlib
import json

import pytest

import tx as txmod
from helpers import Player
from tx import Transaction, TxError

CHAIN_ID = "00112233aabbccdd"


def test_address_format() -> None:
    p = Player()
    expected = "cc" + hashlib.sha256(bytes.fromhex(p.pubkey)).hexdigest()[:40]
    assert p.address == expected
    assert len(p.address) == 42
    assert txmod.is_address(p.address)
    assert not txmod.is_address("cc" + "G" * 40)
    assert not txmod.is_address("xx" + "a" * 40)


def test_private_key_hex_round_trip() -> None:
    p = Player()
    again = txmod.private_key_from_hex(txmod.private_key_to_hex(p.key))
    assert txmod.pubkey_hex(again) == p.pubkey


def test_sign_and_verify() -> None:
    a, b = Player(), Player()
    t = txmod.make_transfer(a.key, b.address, 100, 1, 0, CHAIN_ID)
    assert txmod.signature_ok(t, CHAIN_ID)


def test_changed_amount_breaks_signature() -> None:
    a, b = Player(), Player()
    t = txmod.make_transfer(a.key, b.address, 100, 1, 0, CHAIN_ID)
    data = t.to_dict()
    data["amount"] = 1_000_000
    forged = txmod.tx_from_dict(data)
    assert not txmod.signature_ok(forged, CHAIN_ID)


def test_signature_from_old_chain_fails() -> None:
    a, b = Player(), Player()
    t = txmod.make_transfer(a.key, b.address, 100, 1, 0, CHAIN_ID)
    assert not txmod.signature_ok(t, "ffffffffffffffff")


def test_wrong_key_cannot_sign() -> None:
    a, b = Player(), Player()
    t = Transaction(txmod.TRANSFER, a.pubkey, b.address, 1, 0, 0)
    with pytest.raises(TxError):
        txmod.sign_tx(t, b.key, CHAIN_ID)


def test_txid_ignores_signature() -> None:
    a, b = Player(), Player()
    t = txmod.make_transfer(a.key, b.address, 100, 1, 0, CHAIN_ID)
    unsigned = t.with_signature("")
    assert t.txid() == unsigned.txid()


def test_canonical_bytes_sorted_compact_no_signature() -> None:
    t = Transaction(txmod.TRANSFER, "ab" * 32, "cc" + "0" * 40, 5, 1, 0, "hi", "")
    data = json.loads(t.canonical_bytes())
    assert "signature" not in data
    assert t.canonical_bytes().decode() == json.dumps(
        data, sort_keys=True, separators=(",", ":"))
    assert t.txid() == hashlib.sha256(t.canonical_bytes()).hexdigest()


def test_from_dict_round_trip() -> None:
    a, b = Player(), Player()
    t = txmod.make_transfer(a.key, b.address, 100, 1, 0, CHAIN_ID, "deal")
    assert txmod.tx_from_dict(t.to_dict()) == t


def test_from_dict_rejects_bool_and_float_amounts() -> None:
    base = Transaction(txmod.TRANSFER, "ab" * 32, "cc" + "0" * 40, 5, 1, 0).to_dict()
    for bad in (True, 1.5, "5"):
        data = dict(base)
        data["amount"] = bad
        with pytest.raises(TxError):
            txmod.tx_from_dict(data)


def test_from_dict_rejects_extra_fields() -> None:
    data = Transaction(txmod.TRANSFER, "ab" * 32, "cc" + "0" * 40, 5, 1, 0).to_dict()
    data["bonus"] = 1
    with pytest.raises(TxError):
        txmod.tx_from_dict(data)


def test_memo_limits() -> None:
    a, b = Player(), Player()
    txmod.make_transfer(a.key, b.address, 1, 0, 0, CHAIN_ID, "x" * 64)
    with pytest.raises(TxError):
        txmod.make_transfer(a.key, b.address, 1, 0, 0, CHAIN_ID, "x" * 65)
    with pytest.raises(TxError):
        txmod.make_transfer(a.key, b.address, 1, 0, 0, CHAIN_ID, "line\nbreak")


def test_shape_rules() -> None:
    a = Player()
    bad = [
        Transaction("steal", a.pubkey, a.address, 1, 0, 0),
        Transaction(txmod.TRANSFER, a.pubkey, a.address, 0, 0, 0),
        Transaction(txmod.TRANSFER, a.pubkey, a.address, -5, 0, 0),
        Transaction(txmod.TRANSFER, a.pubkey, "not-an-address", 1, 0, 0),
        Transaction(txmod.TRANSFER, a.pubkey, a.address, txmod.MAX_MONEY, 1, 0),
        Transaction(txmod.BURN, a.pubkey, a.address, 1, 0, 0),
        Transaction(txmod.COINBASE, a.pubkey, a.address, 1, 0, 0),
        Transaction(txmod.COINBASE, "", a.address, 1, 1, 0),
        Transaction(txmod.GOVERNANCE, a.pubkey, "block_reward", 5, 0, 0, "1"),
    ]
    for t in bad:
        with pytest.raises(TxError):
            txmod.check_tx_shape(t)


def test_format_and_parse_coins() -> None:
    assert txmod.format_coins(150_000_000) == "1.5"
    assert txmod.format_coins(50 * txmod.COIN) == "50"
    assert txmod.format_coins(1) == "0.00000001"
    assert txmod.parse_coins("1.5") == 150_000_000
    assert txmod.parse_coins("0.00000001") == 1
    assert txmod.parse_coins(".5") == 50_000_000
    assert txmod.parse_coins("12") == 12 * txmod.COIN
    for bad in ("", ".", "1.2.3", "-1", "1e5", "0.000000001", "abc"):
        with pytest.raises(TxError):
            txmod.parse_coins(bad)
