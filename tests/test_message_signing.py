"""Message signing, and proof that a signed message is never a transaction."""
from __future__ import annotations

import secrets

import pytest

import tx as txmod
from chain import BlockError
from helpers import Player, mine, new_chain
from tx import COIN, Transaction, TxError

CHAIN_ID = "00112233aabbccdd"
OTHER_CHAIN = "ffffffffffffffff"


# ---------- Normal use ----------

def test_sign_and_verify_message() -> None:
    p = Player()
    sig = txmod.sign_message(p.key, "link me to bank account 42", CHAIN_ID)
    assert txmod.verify_message(p.pubkey, "link me to bank account 42", sig, CHAIN_ID)


def test_exact_bytes_match_the_spec() -> None:
    signed = txmod.message_signing_bytes("hi", CHAIN_ID)
    assert signed == b"ClassCoin Signed Message\n" + CHAIN_ID.encode() + b"\nhi"


@pytest.mark.parametrize("change", ["message", "chain", "key", "sig"])
def test_any_change_breaks_the_signature(change: str) -> None:
    p = Player()
    message = "hello"
    sig = txmod.sign_message(p.key, message, CHAIN_ID)
    pubkey, chain_id = p.pubkey, CHAIN_ID
    if change == "message":
        message = "hellO"
    elif change == "chain":
        chain_id = OTHER_CHAIN   # an old signature does not work after a reset
    elif change == "key":
        pubkey = Player().pubkey
    else:
        sig = ("1" if sig[0] == "0" else "0") + sig[1:]
    assert not txmod.verify_message(pubkey, message, sig, chain_id)


@pytest.mark.parametrize("pubkey, message, sig, chain_id", [
    ("zz", "hi", "00" * 64, CHAIN_ID),
    ("00" * 32, "hi", "nothex", CHAIN_ID),
    ("00" * 32, 5, "00" * 64, CHAIN_ID),
    ("00" * 32, "hi", "00" * 64, "not-a-chain-id"),
    ("00" * 32, "x" * (txmod.MESSAGE_MAX + 1), "00" * 64, CHAIN_ID),
])
def test_bad_input_is_false_not_a_crash(pubkey: object, message: object,
                                        sig: object, chain_id: str) -> None:
    assert txmod.verify_message(pubkey, message, sig, chain_id) is False  # type: ignore[arg-type]


def test_too_long_message_cannot_be_signed() -> None:
    with pytest.raises(TxError):
        txmod.sign_message(Player().key, "x" * (txmod.MESSAGE_MAX + 1), CHAIN_ID)


def test_unicode_message() -> None:
    p = Player()
    sig = txmod.sign_message(p.key, "Привет, hola", CHAIN_ID)
    assert txmod.verify_message(p.pubkey, "Привет, hola", sig, CHAIN_ID)


# ---------- A signed message can NEVER be a transaction ----------

def test_domains_never_overlap() -> None:
    """No signing prefix may be the start of another one.

    If this holds, the bytes signed for a message and the bytes signed
    for a tx always differ, so one signature can never fit both.
    """
    domains = txmod.SIGN_DOMAINS
    assert len(set(domains)) == len(domains)
    for a in domains:
        for b in domains:
            if a is not b:
                assert not a.startswith(b)
    # They already differ in the very first byte.
    assert txmod.TX_DOMAIN[0] != txmod.MESSAGE_DOMAIN[0]


def sample_tx(sender: Player, nonce: int = 0) -> Transaction:
    return Transaction(txmod.TRANSFER, sender.pubkey, Player().address,
                       5 * COIN, COIN // 100, nonce, "deal")


def tricky_messages(t: Transaction) -> list[str]:
    """Messages an attacker might ask a victim to sign, hoping it works as a tx."""
    canonical = t.canonical_bytes().decode("ascii")
    full = txmod.signing_message(t, CHAIN_ID).decode("ascii")
    return [
        canonical,
        full,
        full[len(txmod.TX_DOMAIN):],
        f"{CHAIN_ID}:{canonical}",
        f":{canonical}",
        "",
    ]


def test_message_signature_never_works_as_a_tx() -> None:
    victim = Player()
    t = sample_tx(victim)
    for message in tricky_messages(t):
        sig = txmod.sign_message(victim.key, message, CHAIN_ID)
        forged = t.with_signature(sig)
        assert not txmod.signature_ok(forged, CHAIN_ID), message


def test_tx_signature_never_works_as_a_message() -> None:
    victim = Player()
    t = txmod.sign_tx(sample_tx(victim), victim.key, CHAIN_ID)
    for message in tricky_messages(t):
        assert not txmod.verify_message(victim.pubkey, message, t.signature, CHAIN_ID)


def test_signed_bytes_always_differ_random() -> None:
    """Many random txs and messages: the signed bytes are never equal."""
    sender = Player()
    for i in range(200):
        t = sample_tx(sender, i)
        message = secrets.token_hex(i % 40) + t.canonical_bytes().decode("ascii")
        assert txmod.message_signing_bytes(message, CHAIN_ID) != txmod.signing_message(t, CHAIN_ID)


def test_chain_rejects_a_tx_carrying_a_message_signature() -> None:
    """End to end: a block with such a 'transaction' is refused."""
    admin = Player()
    c = new_chain(admin)
    victim = Player()
    mine(c, victim.address)   # victim now has 50 coins
    t = Transaction(txmod.TRANSFER, victim.pubkey, Player().address,
                    10 * COIN, COIN // 100, 0, "")
    sig = txmod.sign_message(victim.key, t.canonical_bytes().decode("ascii"), c.chain_id)
    with pytest.raises(BlockError, match="signature"):
        mine(c, Player().address, [t.with_signature(sig)])
    assert c.ledger.balance(victim.address) == 50 * COIN


def test_governance_cannot_use_a_message_signature() -> None:
    """Even the admin's signed messages can't change the rules."""
    admin = Player()
    c = new_chain(admin)
    t = Transaction(txmod.GOVERNANCE, admin.pubkey, "", 0, 0, 0, '{"block_reward":1}')
    sig = txmod.sign_message(admin.key, t.canonical_bytes().decode("ascii"), c.chain_id)
    with pytest.raises(BlockError, match="signature"):
        mine(c, Player().address, [t.with_signature(sig)])


def test_bad_chain_id_never_validates_a_tx() -> None:
    p = Player()
    t = txmod.sign_tx(sample_tx(p), p.key, CHAIN_ID)
    assert not txmod.signature_ok(t, "nope")
