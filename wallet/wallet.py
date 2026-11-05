#!/usr/bin/env python3
"""ClassCoin wallet (command line).

Your wallet is a KEY. The coins live on the chain. Whoever has the
private key can spend the coins, so keep the key file secret.

Needs Python 3.9 or newer, plus the "cryptography" library.

Windows (PowerShell). Use curl.exe, not curl:
  curl.exe -O http://SERVER:8080/wallet.py
  py wallet.py --server http://SERVER:8080 install     get the library (once)
  py wallet.py --server http://SERVER:8080 new         make a wallet (once)
Linux: python3 instead of py, and the library is: sudo apt install python3-cryptography

  py wallet.py address                             your address
  py wallet.py balance [ADDRESS]                   coins
  py wallet.py history [ADDRESS]                   your transactions
  py wallet.py send TO AMOUNT [--fee F] [--memo M] send coins
  py wallet.py tx TXID                             check one transaction
  py wallet.py collect                             move your game collector into your wallet
  py wallet.py sign-message "TEXT"                 prove you own your address
  py wallet.py verify-message PUBKEY SIG "TEXT"    check someone else's proof
  py wallet.py export-key                          show your private key (backup)
  py wallet.py import-key HEX                      use a key you already have

The key file is in your home folder: .classcoin/wallet.json (keep it secret).
Use --wallet FILE for another file, and new --encrypt to protect it with a password.

This file copies the transaction format from the server's tx.py, using
only the standard library plus cryptography. The bytes must match exactly.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import platform
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from cryptography.exceptions import InvalidSignature, InvalidTag
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
        PublicFormat,
    )
    HAVE_CRYPTO = True
except ImportError:
    # Only "install" works without it. It downloads the library.
    HAVE_CRYPTO = False

COIN = 100_000_000                       # base units in one coin
MEMO_MAX = 64
TX_DOMAIN = "classcoin:"                 # same as server/tx.py
MESSAGE_DOMAIN = "ClassCoin Signed Message\n"
GAME_DOMAIN = "ClassCoin Game Request\n"        # same as server/tx.py
DEFAULT_WALLET = Path.home() / ".classcoin" / "wallet.json"
DEFAULT_SERVER = "http://127.0.0.1:8080"
HEX_DIGITS = "0123456789abcdef"
# Password protection: scrypt makes guessing slow, AES-GCM locks the key.
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
WALLET_AAD = b"classcoin-wallet-v1"


class WalletError(Exception):
    """Something went wrong. The message says what, in plain English."""


# ---------- Coins (whole numbers only, never floats) ----------

def format_coins(units: int) -> str:
    """150000000 -> '1.5'."""
    sign = "-" if units < 0 else ""
    units = abs(units)
    whole = units // COIN
    part = units % COIN
    if part == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}." + str(part).rjust(8, "0").rstrip("0")


def parse_coins(text: str) -> int:
    """'1.5' -> 150000000. At most 8 decimal places."""
    text = text.strip()
    whole, _, part = text.partition(".")
    if whole == "":
        whole = "0"
    if not text.isascii() or not whole.isdigit() or (part and not part.isdigit()):
        raise WalletError(f"not a coin amount: {text}")
    if len(part) > 8:
        raise WalletError("too many decimal places (8 is the most)")
    return int(whole) * COIN + int(part.ljust(8, "0") or "0")


# ---------- Keys and addresses ----------

def is_hex(text: str, length: int) -> bool:
    if len(text) != length:
        return False
    for char in text:
        if char not in HEX_DIGITS:
            return False
    return True


def pubkey_hex(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def private_hex(key: Ed25519PrivateKey) -> str:
    return key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()).hex()


def key_from_hex(text: str) -> Ed25519PrivateKey:
    text = text.strip().lower()
    if not is_hex(text, 64):
        raise WalletError("a private key is 64 hex characters (0-9, a-f)")
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(text))


def address_from_pubkey(pub_hex: str) -> str:
    """Address = 'cc' + first 40 hex chars of sha256(public key)."""
    return "cc" + hashlib.sha256(bytes.fromhex(pub_hex)).hexdigest()[:40]


# ---------- Transactions (same format as server/tx.py) ----------

def canonical_json(tx: dict) -> bytes:
    """Sorted keys, no spaces, no signature. Every computer makes the same bytes."""
    data = dict(tx)
    data.pop("signature", None)
    return json.dumps(data, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def txid_of(tx: dict) -> str:
    return hashlib.sha256(canonical_json(tx)).hexdigest()


def make_transfer(key: Ed25519PrivateKey, to: str, amount: int, fee: int, nonce: int,
                  chain_id: str, memo: str = "") -> dict:
    """Build and sign a transfer."""
    tx = {"type": "transfer", "from_pubkey": pubkey_hex(key), "to": to,
          "amount": amount, "fee": fee, "nonce": nonce, "memo": memo}
    signed = TX_DOMAIN.encode("ascii") + chain_id.encode("ascii") + b":" + canonical_json(tx)
    tx["signature"] = key.sign(signed).hex()
    return tx


# ---------- Messages ----------

def message_bytes(message: str, chain_id: str) -> bytes:
    """What gets signed. The prefix means it can never be a transaction."""
    return (MESSAGE_DOMAIN + chain_id + "\n" + message).encode("utf-8")


def sign_message(key: Ed25519PrivateKey, message: str, chain_id: str) -> str:
    return key.sign(message_bytes(message, chain_id)).hex()


def verify_message(pub_hex: str, message: str, sig_hex: str, chain_id: str) -> bool:
    if not is_hex(pub_hex, 64) or not is_hex(sig_hex, 128):
        return False
    try:
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
        public_key.verify(bytes.fromhex(sig_hex), message_bytes(message, chain_id))
    except (InvalidSignature, ValueError):
        return False
    return True


# ---------- Game requests (Collect) ----------

def game_request_bytes(request: dict, chain_id: str) -> bytes:
    """Its own prefix: a game request can never be a transaction or a message."""
    text = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return (GAME_DOMAIN + chain_id + "\n").encode("ascii") + text.encode("ascii")


# ---------- The wallet file ----------

def lock_key(key_hex: str, password: str) -> dict:
    """Encrypt the key with a password."""
    salt = os.urandom(16)
    nonce = os.urandom(12)
    secret = Scrypt(salt=salt, length=32, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P).derive(
        password.encode("utf-8"))
    ciphertext = AESGCM(secret).encrypt(nonce, bytes.fromhex(key_hex), WALLET_AAD)
    return {"kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P,
            "salt": salt.hex(), "nonce": nonce.hex(), "ciphertext": ciphertext.hex()}


def unlock_key(locked: dict, password: str) -> str:
    """Decrypt the key. Wrong password = WalletError."""
    secret = Scrypt(salt=bytes.fromhex(locked["salt"]), length=32, n=locked["n"],
                    r=locked["r"], p=locked["p"]).derive(password.encode("utf-8"))
    try:
        raw = AESGCM(secret).decrypt(bytes.fromhex(locked["nonce"]),
                                     bytes.fromhex(locked["ciphertext"]), WALLET_AAD)
    except InvalidTag:
        raise WalletError("wrong password") from None
    return raw.hex()


def save_wallet(path: Path, key_hex: str, server: str, password: str | None) -> None:
    """Write the wallet file so only you can read it (mode 600)."""
    if path.exists():
        raise WalletError(f"{path} already exists. Use --wallet to pick another file.")
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    address = address_from_pubkey(pubkey_hex(key_from_hex(key_hex)))
    data: dict = {"version": 1, "server": server, "address": address}   # address is public
    if password:
        data["encrypted_key"] = lock_key(key_hex, password)
    else:
        data["private_key"] = key_hex
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)


def read_wallet(path: Path) -> dict:
    if not path.exists():
        raise WalletError(f"no wallet at {path}. Make one: py wallet.py new")
    mode = stat.S_IMODE(path.stat().st_mode)
    # Windows does not use these Unix permission bits, so we can only check on Linux/Mac.
    if os.name != "nt" and mode & 0o077:
        print(f"WARNING: {path} can be read by other users (mode {mode:o}).")
        print(f"         Anyone who reads it can steal your coins. Fix: chmod 600 {path}")
    with open(path) as f:
        return json.load(f)


def load_key(data: dict) -> Ed25519PrivateKey:
    """Get the private key from the wallet file (asks for the password if needed)."""
    if "private_key" in data:
        return key_from_hex(data["private_key"])
    password = os.environ.get("CLASSCOIN_WALLET_PASSWORD")
    if password is None:
        password = getpass.getpass("Wallet password: ")
    return key_from_hex(unlock_key(data["encrypted_key"], password))


def ask_new_password() -> str:
    first = getpass.getpass("New wallet password: ")
    if len(first) < 8:
        raise WalletError("use at least 8 characters")
    if getpass.getpass("Same password again: ") != first:
        raise WalletError("the two passwords are different")
    return first


# ---------- Talking to the server ----------

class Server:
    """The ClassCoin web site's JSON API (port 8080)."""

    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as err:
            raise WalletError(self._error_text(err)) from None
        except urllib.error.URLError as err:
            raise WalletError(f"can't reach {self.url} ({err.reason})") from None

    def _error_text(self, err: urllib.error.HTTPError) -> str:
        try:
            return json.loads(err.read()).get("error", str(err))
        except ValueError:
            return str(err)

    def get(self, path: str) -> dict:
        return self._request("GET", path)

    def post(self, path: str, body: dict) -> dict:
        return self._request("POST", path, body)

    def unit(self) -> str:
        """What this server counts: "coins", "gallons", "kWh"... (from its skin)."""
        return self._request("GET", "/api/info").get("unit", "coins")


# ---------- Installing the library ----------

def in_virtualenv() -> bool:
    return sys.prefix != sys.base_prefix


def pip_install(extra: list[str]) -> bool:
    """Run pip for THIS Python. True if it worked."""
    command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    if not in_virtualenv():
        command.append("--user")   # no admin rights needed
    print("Running:", " ".join(command + extra))
    return subprocess.call(command + extra) == 0


def cmd_install(server_url: str) -> None:
    """Get the cryptography library: from the ClassCoin server first, then the internet.

    Lesson: this downloads code over plain HTTP. Someone in the middle could
    swap it for evil code. That's why real package tools use HTTPS and hashes.
    """
    if HAVE_CRYPTO:
        print("The cryptography library is already installed. You're ready.")
        return
    host = urllib.parse.urlparse(server_url).hostname or ""
    # Libraries are built for one Python version and one CPU type. Show ours.
    print(f"This is Python {platform.python_version()} on {platform.machine()} "
          f"({struct.calcsize('P') * 8}-bit).")
    print(f"Getting cryptography from the ClassCoin server ({server_url}) ...")
    ok = pip_install(["--no-index", "--find-links", server_url.rstrip("/") + "/wheels/",
                      "--trusted-host", host, "cryptography"])
    if not ok:
        print("The server did not have it. Trying the internet (pypi.org) ...")
        ok = pip_install(["cryptography"])
    if not ok:
        raise WalletError("could not install cryptography. Ask your instructor.")
    print("Installed! Next:  py wallet.py --server " + server_url + " new")


# ---------- Commands ----------

def cmd_new(args: argparse.Namespace, key_hex: str | None = None) -> None:
    password = ask_new_password() if args.encrypt else None
    if key_hex is None:
        key_hex = private_hex(Ed25519PrivateKey.generate())
    key = key_from_hex(key_hex)
    save_wallet(args.wallet, key_hex, args.server or DEFAULT_SERVER, password)
    print(f"Wallet saved in {args.wallet}")
    print(f"Your address: {address_from_pubkey(pubkey_hex(key))}")
    print("BACK UP your key (py wallet.py export-key). Lose it = lose your coins.")


def my_address(data: dict) -> str:
    """Your address without asking for the password (it's public)."""
    if "address" in data:
        return data["address"]
    return address_from_pubkey(pubkey_hex(load_key(data)))


def cmd_balance(args: argparse.Namespace, server: Server, data: dict) -> None:
    address = args.address or my_address(data)
    info = server.get(f"/api/address/{address}")
    print(f"Address: {info['address']}")
    print(f"Balance: {format_coins(info['balance'])} {server.unit()}")
    if info["pending_nonce"] != info["nonce"]:
        print(f"Waiting in the mempool: {info['pending_nonce'] - info['nonce']} tx(s)")


def cmd_history(args: argparse.Namespace, server: Server, data: dict) -> None:
    address = args.address or my_address(data)
    info = server.get(f"/api/address/{address}")
    print(f"History for {address} (oldest first)")
    for row in info["txs"][-50:]:
        sign = "+" if row["change"] > 0 else ""
        print(f"  block {row['height']:>6}  {row['type']:<10} "
              f"{sign}{format_coins(row['change']):>14}  {row['txid'][:12]}  {row['memo']}")
    if not info["txs"]:
        print("  (no transactions yet)")


def cmd_send(args: argparse.Namespace, server: Server, data: dict) -> None:
    to = args.to.strip().lower()
    if not (to.startswith("cc") and is_hex(to[2:], 40)):
        raise WalletError("TO must be an address like cc1234... (42 characters)")
    if len(args.memo) > MEMO_MAX:
        raise WalletError(f"memo is longer than {MEMO_MAX} characters")
    amount = parse_coins(args.amount)
    key = load_key(data)
    sender = address_from_pubkey(pubkey_hex(key))
    chain = server.get("/api/info")
    fee = chain["min_fee"] if args.fee is None else parse_coins(args.fee)
    account = server.get(f"/api/address/{sender}")
    if account["balance"] < amount + fee:
        raise WalletError(f"not enough coins: you have {format_coins(account['balance'])}")
    unit = chain.get("unit", "coins")
    print(f"Send {format_coins(amount)} {unit} to {to}")
    print(f"Fee {format_coins(fee)}, memo {args.memo!r}, nonce {account['pending_nonce']}")
    if not args.yes and input("Type yes to send: ").strip().lower() != "yes":
        print("Not sent.")
        return
    tx = make_transfer(key, to, amount, fee, account["pending_nonce"], chain["chain_id"],
                       args.memo)
    result = server.post("/api/tx", tx)
    print(f"Sent! txid {result['txid']}")
    print(f"It is in the mempool now. Watch it: {server.url}/tx/{result['txid']}")


def cmd_collect(args: argparse.Namespace, server: Server, data: dict) -> None:
    """Sign a Collect request. The game sends your collector coins to this wallet."""
    key = load_key(data)
    address = address_from_pubkey(pubkey_hex(key))
    chain_id = server.get("/api/info")["chain_id"]
    request = {"action": "collect", "address": address, "time": int(time.time())}
    signature = key.sign(game_request_bytes(request, chain_id)).hex()
    reply = server.post("/api/game/collect", {"request": request, "pubkey": pubkey_hex(key),
                                              "signature": signature})
    result = reply["result"]
    unit = server.unit()
    print(f"Collected {result['amount_coins']} {unit} for {result['alias']}.")
    print("They arrive with the next block. Still waiting for you: "
          f"{format_coins(result['left'])} {unit}.")


def cmd_tx(args: argparse.Namespace, server: Server) -> None:
    info = server.get(f"/api/tx/{args.txid}")
    unit = server.unit()
    print(f"{info['type']} {format_coins(info['amount'])} {unit}, fee {format_coins(info['fee'])}")
    print(f"From {info['from'] or 'new coins'} to {info['to'] or 'nobody'}")
    print(f"Status: {info['status']}, {info['confirmations']} confirmation(s)")


def cmd_sign_message(args: argparse.Namespace, server: Server, data: dict) -> None:
    key = load_key(data)
    chain_id = args.chain_id or server.get("/api/info")["chain_id"]
    pub = pubkey_hex(key)
    print(f"Message:    {args.message}")
    print(f"Chain id:   {chain_id}")
    print(f"Address:    {address_from_pubkey(pub)}")
    print(f"Public key: {pub}")
    print(f"Signature:  {sign_message(key, args.message, chain_id)}")


def cmd_verify_message(args: argparse.Namespace, server: Server) -> None:
    chain_id = args.chain_id or server.get("/api/info")["chain_id"]
    if verify_message(args.pubkey.lower(), args.message, args.signature.lower(), chain_id):
        print(f"GOOD: {address_from_pubkey(args.pubkey.lower())} signed this message.")
    else:
        print("BAD: this signature does not match (wrong text, key, signature or chain).")
        sys.exit(1)


def cmd_export_key(data: dict) -> None:
    key = load_key(data)
    print("Your PRIVATE key. Anyone who sees this can take all your coins:")
    print(private_hex(key))


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClassCoin wallet")
    parser.add_argument("--wallet", type=Path, default=DEFAULT_WALLET, help="wallet file")
    parser.add_argument("--server", help="like http://192.168.50.100:8080")
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("new", help="make a new wallet")
    new.add_argument("--encrypt", action="store_true", help="protect it with a password")
    sub.add_parser("install", help="download the cryptography library (once)")
    sub.add_parser("address", help="show your address")
    for name in ("balance", "history"):
        command = sub.add_parser(name)
        command.add_argument("address", nargs="?", help="any address (default: yours)")
    send = sub.add_parser("send", help="send coins")
    send.add_argument("to")
    send.add_argument("amount", help="coins, like 2.5")
    send.add_argument("--fee", help="coins (default: the minimum fee)")
    send.add_argument("--memo", default="", help=f"short note, up to {MEMO_MAX} characters")
    send.add_argument("--yes", action="store_true", help="don't ask before sending")
    tx = sub.add_parser("tx", help="check a transaction")
    tx.add_argument("txid")
    sign = sub.add_parser("sign-message", help="sign a message with your key")
    sign.add_argument("message")
    sign.add_argument("--chain-id", help="sign offline for this chain id")
    verify = sub.add_parser("verify-message", help="check a signed message")
    verify.add_argument("pubkey")
    verify.add_argument("signature")
    verify.add_argument("message")
    verify.add_argument("--chain-id")
    sub.add_parser("collect", help="collect your game coins into this wallet")
    sub.add_parser("export-key", help="show your private key")
    imp = sub.add_parser("import-key", help="make a wallet file from a key you have")
    imp.add_argument("key_hex")
    imp.add_argument("--encrypt", action="store_true")
    return parser.parse_args(argv)


def needs_wallet(args: argparse.Namespace) -> bool:
    """Some commands work without a wallet file (looking up other people)."""
    if args.command in ("tx", "verify-message"):
        return False
    if args.command in ("balance", "history") and args.address:
        return False
    return True


def run(args: argparse.Namespace) -> None:
    if args.command == "install":
        cmd_install(args.server or DEFAULT_SERVER)
        return
    if not HAVE_CRYPTO:
        raise WalletError("the cryptography library is missing. Run first:\n"
                          "  py wallet.py --server http://SERVER:8080 install")
    if args.command == "new":
        cmd_new(args)
        return
    if args.command == "import-key":
        key_hex = args.key_hex.strip().lower()
        key_from_hex(key_hex)   # checks it is a real key
        cmd_new(args, key_hex)
        return
    data: dict = {}
    if needs_wallet(args) or args.wallet.exists():
        data = read_wallet(args.wallet)
    server = Server(args.server or data.get("server") or DEFAULT_SERVER)
    if args.command == "address":
        print(my_address(data))
    elif args.command == "balance":
        cmd_balance(args, server, data)
    elif args.command == "history":
        cmd_history(args, server, data)
    elif args.command == "send":
        cmd_send(args, server, data)
    elif args.command == "tx":
        cmd_tx(args, server)
    elif args.command == "collect":
        cmd_collect(args, server, data)
    elif args.command == "sign-message":
        cmd_sign_message(args, server, data)
    elif args.command == "verify-message":
        cmd_verify_message(args, server)
    elif args.command == "export-key":
        cmd_export_key(data)


def safe_printing() -> None:
    """Never crash on a memo the console can't show (some Windows consoles)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    safe_printing()
    args = parse_args(argv)
    try:
        run(args)
    except WalletError as err:
        print(f"Error: {err}")
        return 1
    except KeyboardInterrupt:
        print()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
