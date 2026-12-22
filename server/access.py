"""Limited tokens for other programs, and one-time join codes for the Pis.

Limited token: a password for a PROGRAM (ForgeRange, the service checker).
It can only do what its scopes say. It can never reset a chain, change a
rule or move coins. Only the admin token can do those things.

Join code: a one-time code that turns a Pi into a rig. The Pi trades the
code for its rig key, so nobody has to copy a key by hand.

We store only hashes. A stolen database does not give away tokens or codes.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import time

import stratum
from admin import Admin, AdminError, Who
from db import Database

SCOPES = {
    "read": "see the server's status, the rigs and the player aliases",
    "players": "add players, set their wallet address, and log them in",
    "rigs": "make join codes for rigs, and pause them",
    "pause": "pause and resume rigs when a service check fails",
}
TOKEN_NAME = re.compile(r"^[a-z][a-z0-9-]{1,29}$")
JOIN_SECONDS = 24 * 3600
# No 0/O or 1/l/i, so a person can type it.
CODE_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"
CODE_PATTERN = re.compile(r"^[a-z2-9]{4}-[a-z2-9]{4}-[a-z2-9]{4}$")


def hash_secret(text: str) -> str:
    """Tokens and codes are long and random, so one fast hash is enough."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ApiTokens:
    """The limited tokens on this server."""

    def __init__(self, database: Database, admin: Admin) -> None:
        self.db = database
        self.admin = admin

    def add(self, name: str, scopes: list[str], who: Who) -> str:
        """Make a token. Returns it (shown once). Same name = the old one stops working."""
        name = name.strip().lower()
        if not TOKEN_NAME.match(name):
            raise AdminError("token name: 2-30 characters, a-z first, then a-z 0-9 -")
        wanted = sorted(set(scopes))
        if not wanted:
            raise AdminError(f"give at least one scope: {', '.join(SCOPES)}")
        for scope in wanted:
            if scope not in SCOPES:
                raise AdminError(f"unknown scope {scope!r}. Pick from: {', '.join(SCOPES)}")
        token = secrets.token_urlsafe(32)
        self.db.save_api_token(name, hash_secret(token), ",".join(wanted))
        self.admin._log(who, "token add", {"name": name, "scopes": wanted})
        return token

    def remove(self, name: str, who: Who) -> None:
        if not self.db.delete_api_token(name.strip().lower()):
            raise AdminError(f"no token called {name}")
        self.admin._log(who, "token remove", {"name": name})

    def view(self) -> list[dict]:
        return self.db.api_tokens()

    def check(self, token: str) -> tuple[str, set[str]] | None:
        """(name, scopes) if this token is real, else None."""
        found = self.db.find_api_token(hash_secret(token))
        if found is None:
            return None
        return found["name"], set(found["scopes"].split(","))


class JoinCodes:
    """One-time codes. A Pi trades one for a rig id and a rig key."""

    def __init__(self, database: Database, admin: Admin) -> None:
        self.db = database
        self.admin = admin

    def new(self, rig_id: str, rig_class: str, city_system: str, who: Who) -> str:
        """Make a code for a new rig, or for a rig whose Pi was replaced."""
        rig_id = rig_id.strip().lower()
        if not stratum.is_rig_id(rig_id):
            raise AdminError("rig id: a-z, 0-9 and -, at most 20 characters")
        if rig_class not in stratum.RIG_CLASSES:
            raise AdminError("class must be dedicated or city")
        city_system = self.admin._clean_text(city_system, 60)
        code = "-".join("".join(secrets.choice(CODE_CHARS) for _ in range(4)) for _ in range(3))
        self.db.save_join_code(hash_secret(code), rig_id, rig_class, city_system,
                               int(time.time()) + JOIN_SECONDS)
        self.admin._log(who, "rig join code", {"rig_id": rig_id, "class": rig_class})
        return code

    def look(self, code: str) -> dict | None:
        """The rig this code is for, or None. Does not use the code up."""
        if not CODE_PATTERN.match(code):
            return None
        return self.db.find_join_code(hash_secret(code), int(time.time()))

    def use(self, code: str, ip: str) -> dict | None:
        """Use the code up. Registers the rig (or gives it a new key)."""
        found = self.look(code)
        if found is None:
            return None
        self.db.delete_join_code(hash_secret(code))
        who = Who("join code", ip)
        rig_id = found["rig_id"]
        if any(row["rig_id"] == rig_id for row in self.db.all_rigs()):
            self.admin.update_rig(rig_id, {"rig_class": found["rig_class"]}, who)
            key = self.admin.rotate_rig_key(rig_id, who)
        else:
            key = self.admin.add_rig(rig_id, found["rig_class"], found["city_system"], who)
        return {"rig_id": rig_id, "rig_class": found["rig_class"], "key": key}
