"""Transactions, signatures and addresses.

A transaction is a small JSON object. These are its fields:
  type        "transfer", "coinbase", "governance" or "burn"
  from_pubkey sender's public key (64 hex chars), "" for coinbase
  to          receiver's address ("" for burn and governance)
  amount      base units (1 coin = 100,000,000 base units)
  fee         base units paid to the miner
  nonce       sender's transaction count. Stops replay attacks.
  memo        short note (shop item, bounty, deal).
              Governance puts its changes here as JSON: {"block_reward": 10000000000}
  signature   Ed25519 signature (128 hex chars), "" for coinbase

Keys are Ed25519. An address is "cc" + the first 40 hex chars of sha256(pubkey).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

COIN = 100_000_000          # base units in one coin
MAX_MONEY = 2**63 - 1       # biggest number SQLite can store. No amount may go past it.
MEMO_MAX = 64               # normal memo limit (characters)
GOVERNANCE_MEMO_MAX = 1024  # governance memos hold a JSON object of changes, so they may be longer

TRANSFER = "transfer"
COINBASE = "coinbase"
GOVERNANCE = "governance"
BURN = "burn"
TX_TYPES = (TRANSFER, COINBASE, GOVERNANCE, BURN)

FIELDS = ("type", "from_pubkey", "to", "amount", "fee", "nonce", "memo", "signature")
INT_FIELDS = ("amount", "fee", "nonce")
HEX_DIGITS = "0123456789abcdef"


class TxError(ValueError):
    """A transaction breaks a rule."""


# ---------- Coin amounts ----------

def format_coins(units: int) -> str:
    """Show base units as coins, like 150000000 -> '1.5'. No floats."""
    sign = "-" if units < 0 else ""
    units = abs(units)
    whole = units // COIN
    part = units % COIN
    if part == 0:
        return f"{sign}{whole}"
    text = str(part).rjust(8, "0").rstrip("0")
    return f"{sign}{whole}.{text}"


def parse_coins(text: str) -> int:
    """Read coins typed by a person, like '1.5' -> 150000000. No floats."""
    text = text.strip()
    if not text.isascii() or text.count(".") > 1 or text in ("", "."):
        raise TxError(f"not a coin amount: {text!r}")
    whole, _, part = text.partition(".")
    if whole == "":
        whole = "0"
    if not whole.isdigit() or (part != "" and not part.isdigit()):
        raise TxError(f"not a coin amount: {text!r}")
    if len(part) > 8:
        raise TxError("too many decimal places (8 is the most)")
    return int(whole) * COIN + int(part.ljust(8, "0") or "0")


# ---------- Keys and addresses ----------

def is_hex(text: str, length: int) -> bool:
    """True if text is exactly `length` lowercase hex characters."""
    if len(text) != length:
        return False
    for char in text:
        if char not in HEX_DIGITS:
            return False
    return True


def address_from_pubkey(pubkey_hex: str) -> str:
    """Turn a public key (hex) into an address."""
    if not is_hex(pubkey_hex, 64):
        raise TxError("public key must be 64 lowercase hex characters")
    digest = hashlib.sha256(bytes.fromhex(pubkey_hex)).hexdigest()
    return "cc" + digest[:40]


def address_from_pubkey_or_none(pubkey_hex: str) -> str | None:
    """Like address_from_pubkey, but None for a broken key instead of an error."""
    if not isinstance(pubkey_hex, str) or not is_hex(pubkey_hex, 64):
        return None
    return address_from_pubkey(pubkey_hex)


def is_address(text: str) -> bool:
    """True if text looks like a ClassCoin address."""
    return text.startswith("cc") and is_hex(text[2:], 40)


def new_private_key() -> Ed25519PrivateKey:
    """Make a brand new random private key."""
    return Ed25519PrivateKey.generate()


def private_key_to_hex(key: Ed25519PrivateKey) -> str:
    """Save a private key as 64 hex chars. Keep this secret!"""
    raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    return raw.hex()


def private_key_from_hex(text: str) -> Ed25519PrivateKey:
    """Load a private key from 64 hex chars."""
    if not is_hex(text, 64):
        raise TxError("private key must be 64 lowercase hex characters")
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(text))


def pubkey_hex(key: Ed25519PrivateKey) -> str:
    """Get the public key (hex) that matches a private key."""
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return raw.hex()


# ---------- The transaction ----------

@dataclass(frozen=True)
class Transaction:
    """One transaction. Frozen: once made, it cannot be changed."""

    type: str
    from_pubkey: str
    to: str
    amount: int
    fee: int
    nonce: int
    memo: str = ""
    signature: str = ""

    def to_dict(self) -> dict[str, Any]:
        """All fields as a plain dict (for JSON)."""
        return {
            "type": self.type,
            "from_pubkey": self.from_pubkey,
            "to": self.to,
            "amount": self.amount,
            "fee": self.fee,
            "nonce": self.nonce,
            "memo": self.memo,
            "signature": self.signature,
        }

    def canonical_bytes(self) -> bytes:
        """The exact bytes that get hashed and signed.

        Sorted keys, no spaces, no signature. Every computer must make
        the same bytes, or hashes and signatures would not match.
        """
        data = self.to_dict()
        del data["signature"]
        text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return text.encode("ascii")

    def txid(self) -> str:
        """Transaction id = sha256 of the canonical bytes (hex)."""
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    def sender(self) -> str:
        """Address of the sender, or '' for coinbase."""
        if self.from_pubkey == "":
            return ""
        return address_from_pubkey(self.from_pubkey)

    def with_signature(self, signature_hex: str) -> Transaction:
        """Return a copy with a signature added."""
        return Transaction(self.type, self.from_pubkey, self.to, self.amount,
                           self.fee, self.nonce, self.memo, signature_hex)


def tx_from_dict(data: Any) -> Transaction:
    """Build a Transaction from JSON data. Checks field names and types."""
    if not isinstance(data, dict):
        raise TxError("transaction must be a JSON object")
    if sorted(data.keys()) != sorted(FIELDS):
        raise TxError(f"transaction needs exactly these fields: {', '.join(FIELDS)}")
    for name in FIELDS:
        value = data[name]
        if name in INT_FIELDS:
            # bool is a kind of int in Python, so check for it on purpose.
            if not isinstance(value, int) or isinstance(value, bool):
                raise TxError(f"{name} must be a whole number")
        elif not isinstance(value, str):
            raise TxError(f"{name} must be text")
    return Transaction(**data)


# ---------- Signing domains ----------
# One key can sign many kinds of things: transactions, messages, and
# later game requests. Each kind starts with its own fixed prefix
# (a "domain"). The prefixes all start differently, so the bytes signed
# for one kind can never be the same as the bytes signed for another.
# That is why a signed message can never be used as a transaction.
#
# Rule: no prefix may be the start of another prefix. A test checks this.
# Add new kinds of signatures HERE, with their own prefix.

TX_DOMAIN = b"classcoin:"                        # + chain_id + ":" + tx JSON
MESSAGE_DOMAIN = b"ClassCoin Signed Message\n"   # + chain_id + "\n" + message
GAME_DOMAIN = b"ClassCoin Game Request\n"        # + chain_id + "\n" + request JSON
SIGN_DOMAINS = (TX_DOMAIN, MESSAGE_DOMAIN, GAME_DOMAIN)

MESSAGE_MAX = 1024   # longest message you may sign (characters)


def _chain_id_bytes(chain_id: str) -> bytes:
    """A chain id is always 16 hex characters. Anything else is a mistake."""
    if not is_hex(chain_id, 16):
        raise TxError("chain id must be 16 lowercase hex characters")
    return chain_id.encode("ascii")


# ---------- Signing transactions ----------

def signing_message(tx: Transaction, chain_id: str) -> bytes:
    """What actually gets signed: the tx domain, the chain id, the canonical bytes.

    Putting the chain id in means a signature from an old chain
    (before a reset) is useless on the new chain.
    """
    return TX_DOMAIN + _chain_id_bytes(chain_id) + b":" + tx.canonical_bytes()


def sign_tx(tx: Transaction, key: Ed25519PrivateKey, chain_id: str) -> Transaction:
    """Sign a transaction. Return the signed copy."""
    if pubkey_hex(key) != tx.from_pubkey:
        raise TxError("this key does not match from_pubkey")
    signature = key.sign(signing_message(tx, chain_id))
    return tx.with_signature(signature.hex())


def signature_ok(tx: Transaction, chain_id: str) -> bool:
    """True if the signature was made by the from_pubkey key."""
    try:
        signed_bytes = signing_message(tx, chain_id)
    except TxError:
        return False
    return _ed25519_ok(tx.from_pubkey, signed_bytes, tx.signature)


def _ed25519_ok(pubkey_hex_text: str, signed_bytes: bytes, signature_hex: str) -> bool:
    """True if the signature over these exact bytes was made by this public key."""
    if not is_hex(pubkey_hex_text, 64) or not is_hex(signature_hex, 128):
        return False
    try:
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex_text))
        public_key.verify(bytes.fromhex(signature_hex), signed_bytes)
    except (InvalidSignature, ValueError):
        return False
    return True


# ---------- Signing messages (prove you own an address) ----------

def message_signing_bytes(message: str, chain_id: str) -> bytes:
    """What gets signed for a message.

    "ClassCoin Signed Message\\n" + chain_id + "\\n" + message
    The prefix is different from the transaction prefix, so these bytes
    can never be a transaction. The chain id stops reuse after a reset.
    """
    if not isinstance(message, str):
        raise TxError("message must be text")
    if len(message) > MESSAGE_MAX:
        raise TxError(f"message is longer than {MESSAGE_MAX} characters")
    return MESSAGE_DOMAIN + _chain_id_bytes(chain_id) + b"\n" + message.encode("utf-8")


def game_request_bytes(request: dict, chain_id: str) -> bytes:
    """What gets signed for a game request (like Collect).

    Its own prefix: a game request can never be a transaction or a message.
    The request is canonical JSON (sorted keys, no spaces), like a tx.
    """
    text = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return GAME_DOMAIN + _chain_id_bytes(chain_id) + b"\n" + text.encode("ascii")


def sign_game_request(key: Ed25519PrivateKey, request: dict, chain_id: str) -> str:
    return key.sign(game_request_bytes(request, chain_id)).hex()


def verify_game_request(pubkey: str, request: dict, sig: str, chain_id: str) -> bool:
    """True if pubkey signed this request on this chain. Never raises."""
    try:
        signed_bytes = game_request_bytes(request, chain_id)
    except (TxError, TypeError, ValueError):
        return False
    return _ed25519_ok(pubkey, signed_bytes, sig)


def sign_message(key: Ed25519PrivateKey, message: str, chain_id: str) -> str:
    """Sign a message with your key. Return the signature (128 hex chars)."""
    signature = key.sign(message_signing_bytes(message, chain_id))
    return signature.hex()


def verify_message(pubkey: str, message: str, sig: str, chain_id: str) -> bool:
    """True if `pubkey` signed `message` on this chain. Never raises.

    Tip: to check that someone owns an ADDRESS, also check that
    address_from_pubkey(pubkey) is that address.
    """
    try:
        signed_bytes = message_signing_bytes(message, chain_id)
    except TxError:
        return False
    return _ed25519_ok(pubkey, signed_bytes, sig)


# ---------- Shape checks (no balances needed) ----------

def _check_memo(tx: Transaction) -> None:
    """Memos must be short and printable."""
    limit = GOVERNANCE_MEMO_MAX if tx.type == GOVERNANCE else MEMO_MAX
    if len(tx.memo) > limit:
        raise TxError(f"memo is longer than {limit} characters")
    if not tx.memo.isprintable():
        raise TxError("memo has characters that cannot be printed")


def _check_numbers(tx: Transaction) -> None:
    """Amounts, fees and nonces must be in range."""
    if tx.amount < 0 or tx.fee < 0 or tx.nonce < 0:
        raise TxError("amount, fee and nonce cannot be negative")
    if tx.amount + tx.fee > MAX_MONEY or tx.nonce > MAX_MONEY:
        raise TxError("number is too big")


def _check_coinbase_shape(tx: Transaction) -> None:
    """Coinbase: new coins, no sender, no signature."""
    if tx.from_pubkey != "" or tx.signature != "":
        raise TxError("coinbase has no sender and no signature")
    if tx.fee != 0:
        raise TxError("coinbase cannot pay a fee")
    if not is_address(tx.to):
        raise TxError("coinbase must pay a valid address")


def _check_sender_shape(tx: Transaction) -> None:
    """Every type except coinbase has a sender."""
    if not is_hex(tx.from_pubkey, 64):
        raise TxError("from_pubkey must be 64 lowercase hex characters")
    if tx.signature != "" and not is_hex(tx.signature, 128):
        raise TxError("signature must be 128 lowercase hex characters")


def check_tx_shape(tx: Transaction) -> None:
    """Rules we can check by looking at one transaction alone."""
    if tx.type not in TX_TYPES:
        raise TxError(f"unknown transaction type: {tx.type}")
    _check_numbers(tx)
    _check_memo(tx)
    if tx.type == COINBASE:
        _check_coinbase_shape(tx)
        return
    _check_sender_shape(tx)
    if tx.type == TRANSFER:
        if not is_address(tx.to):
            raise TxError("transfer must go to a valid address")
        if tx.amount == 0:
            raise TxError("transfer amount must be more than zero")
    elif tx.type == BURN:
        if tx.to != "":
            raise TxError("burn has no receiver (to must be empty)")
        if tx.amount == 0:
            raise TxError("burn amount must be more than zero")
    elif tx.type == GOVERNANCE:
        if tx.amount != 0 or tx.fee != 0:
            raise TxError("governance moves no coins (amount and fee must be 0)")
        if tx.to != "":
            raise TxError("governance has no receiver (to must be empty)")


# ---------- Helpers to make transactions ----------

def make_transfer(key: Ed25519PrivateKey, to: str, amount: int, fee: int,
                  nonce: int, chain_id: str, memo: str = "") -> Transaction:
    """Make and sign a transfer."""
    tx = Transaction(TRANSFER, pubkey_hex(key), to, amount, fee, nonce, memo)
    check_tx_shape(tx)
    return sign_tx(tx, key, chain_id)


def make_burn(key: Ed25519PrivateKey, amount: int, fee: int, nonce: int,
              chain_id: str, memo: str = "") -> Transaction:
    """Make and sign a burn (coins are destroyed)."""
    tx = Transaction(BURN, pubkey_hex(key), "", amount, fee, nonce, memo)
    check_tx_shape(tx)
    return sign_tx(tx, key, chain_id)


def make_governance(admin_key: Ed25519PrivateKey, changes_json: str,
                    nonce: int, chain_id: str) -> Transaction:
    """Make and sign a parameter change.

    changes_json comes from params.changes_to_memo(), for example
    '{"block_reward":10000000000}'. All changes in one tx happen together.
    """
    tx = Transaction(GOVERNANCE, pubkey_hex(admin_key), "", 0, 0, nonce, changes_json)
    check_tx_shape(tx)
    return sign_tx(tx, admin_key, chain_id)


def make_coinbase(to: str, amount: int, height: int, memo: str = "") -> Transaction:
    """Make the coinbase (new coins for the block finder).

    nonce = block height, so every coinbase has a different txid.
    """
    tx = Transaction(COINBASE, "", to, amount, 0, height, memo)
    check_tx_shape(tx)
    return tx
