"""Players: passwords, flag tokens, linking a wallet, signed game requests.

Flag token = HMAC-SHA256(server_flag_secret, alias), as hex. A flag file is
valid only if its token matches its name. That stops planting flags for
fake names. Rotating the secret makes every old flag invalid at once.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

import tx as txmod
from db import Database

# Passwords: scrypt from the standard library. Slow on purpose, so guessing is slow.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
PASSWORD_MIN = 8
PASSWORD_MAX = 128
FLAG_SECRET_KEY = "flag_secret"      # stored in the meta table
LINK_SECONDS = 600                   # a link challenge works for 10 minutes
REQUEST_SECONDS = 300                # a signed game request is good for 5 minutes
# Easy-to-read characters for starting passwords (no 0/O or 1/l mix-ups).
PASSWORD_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"


class GameError(ValueError):
    """A game action was refused. The message says why, in plain English."""


# ---------- Passwords ----------

def hash_password(password: str) -> str:
    """Store this, never the password: scrypt$n$r$p$salt$hash."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R,
                            p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    """True if the password matches the stored hash."""
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                            dklen=len(expected))
    return hmac.compare_digest(digest, expected)


def is_password_hash(text: str) -> bool:
    """True if this looks exactly like a hash hash_password() makes."""
    start = f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}$"
    salt, sep, digest = text.removeprefix(start).partition("$")
    return (text.startswith(start) and sep == "$" and txmod.is_hex(salt, 32)
            and txmod.is_hex(digest, 64))


def check_new_password(password: str) -> None:
    if len(password) < PASSWORD_MIN or len(password) > PASSWORD_MAX:
        raise GameError(f"a password needs {PASSWORD_MIN} to {PASSWORD_MAX} characters")


def new_password() -> str:
    """A starting password the instructor hands out, like 'kp7m-x3qa-9t2h'."""
    groups = []
    for _ in range(3):
        groups.append("".join(secrets.choice(PASSWORD_CHARS) for _ in range(4)))
    return "-".join(groups)


# ---------- Flag tokens ----------

class FlagTokens:
    """Makes and checks flag tokens with the server's secret."""

    def __init__(self, db: Database) -> None:
        self.db = db
        if not self.db.get_meta(FLAG_SECRET_KEY):
            self.rotate()

    def _secret(self) -> bytes:
        return bytes.fromhex(self.db.get_meta(FLAG_SECRET_KEY) or "")

    def rotate(self) -> None:
        """New secret: every flag file out there stops working."""
        self.db.set_meta(FLAG_SECRET_KEY, secrets.token_hex(32))

    def token(self, alias: str) -> str:
        return hmac.new(self._secret(), alias.encode("utf-8"), hashlib.sha256).hexdigest()

    def valid(self, alias: str, token: str) -> bool:
        return hmac.compare_digest(self.token(alias).encode(), token.strip().lower().encode())


# ---------- Linking a wallet (signed message) ----------

class LinkChallenges:
    """One-time challenges a player signs to prove they own an address."""

    def __init__(self) -> None:
        self.open: dict[str, tuple[str, float]] = {}   # challenge -> (alias, expiry)

    def new(self, alias: str) -> str:
        self._forget_old()
        challenge = f"classcoin-link:{alias}:{secrets.token_hex(8)}"
        self.open[challenge] = (alias, time.time() + LINK_SECONDS)
        return challenge

    def use(self, challenge: str, alias: str, pubkey: str, signature: str,
            chain_id: str) -> str:
        """Check the signature and use up the challenge. Returns the proven address."""
        self._forget_old()
        found = self.open.get(challenge)
        if found is None or found[0] != alias:
            raise GameError("that challenge is unknown or too old. Get a new one.")
        if not txmod.verify_message(pubkey, challenge, signature, chain_id):
            raise GameError("the signature does not match (wrong key, text or chain)")
        del self.open[challenge]
        return txmod.address_from_pubkey(pubkey)

    def _forget_old(self) -> None:
        now = time.time()
        for challenge, (alias, expiry) in list(self.open.items()):
            if expiry < now:
                del self.open[challenge]


# ---------- Signed game requests (Collect) ----------

class GameRequests:
    """Checks signed game requests and stops the same one being sent twice."""

    def __init__(self) -> None:
        self.used: dict[str, float] = {}   # signature -> when we can forget it

    def check(self, request: object, pubkey: str, signature: str, chain_id: str,
              action: str) -> str:
        """Check a request like {"action": "collect", "address": "cc..", "time": 1700000000}.

        Returns the address that signed it.
        """
        if not isinstance(request, dict) or sorted(request) != ["action", "address", "time"]:
            raise GameError("a request has exactly: action, address, time")
        if request["action"] != action:
            raise GameError(f"this is not a {action} request")
        sent_at = request["time"]
        if not isinstance(sent_at, int) or isinstance(sent_at, bool):
            raise GameError("time must be a whole number (unix time)")
        if abs(time.time() - sent_at) > REQUEST_SECONDS:
            raise GameError("this request is too old (or your clock is wrong)")
        if not isinstance(pubkey, str) or not isinstance(signature, str):
            raise GameError("send pubkey and signature as text")
        address = request["address"]
        if not isinstance(address, str) or txmod.address_from_pubkey_or_none(pubkey) != address:
            raise GameError("the public key does not match the address")
        if not txmod.verify_game_request(pubkey, request, signature, chain_id):
            raise GameError("bad signature")
        self._forget_old()
        if signature in self.used:
            raise GameError("this exact request was already used (replay)")
        self.used[signature] = time.time() + 2 * REQUEST_SECONDS
        return address

    def _forget_old(self) -> None:
        now = time.time()
        for signature, expiry in list(self.used.items()):
            if expiry < now:
                del self.used[signature]
