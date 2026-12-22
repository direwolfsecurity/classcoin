"""Player pages: log in, see your flag token and collector, link a wallet, collect.

  /login               log in with your alias and password
  /enter/{ticket}      one-time log-in link (ForgeRange's "Open" button)
  /player/{alias}      public stats; your private view when you are logged in
  /api/player/...      JSON for the pages above
  /api/game/collect    a SIGNED collect request (works with no login: the key is the proof)

Passwords protect the player page. Your wallet KEY protects your coins.
Logging in over plain HTTP (8080) sends your password where anyone on the
network can sniff it. Use HTTPS (8443). That difference is a lab.
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from game.economy import Game
from game.players import GameError, check_new_password, check_password, hash_password
from web import RateLimiter, page

log = logging.getLogger("playerweb")

COOKIE = "cc_player"
SESSION_SECONDS = 8 * 3600
TICKET_SECONDS = 60                   # a one-time log-in link works for a minute
CSRF_HEADER = "x-classcoin-player"    # our pages send it; other web sites can't
MAX_BODY_BYTES = 8192

router = APIRouter()


class PlayerRefused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class PlayerSessions:
    """Logged-in players: session id -> (alias, expiry)."""

    def __init__(self) -> None:
        self.open: dict[str, tuple[str, float]] = {}
        self.tickets: dict[str, tuple[str, float]] = {}   # one-time link -> (alias, expiry)
        self.login_limiter = RateLimiter(10, 60)   # 10 tries a minute per IP

    def new_ticket(self, alias: str) -> str:
        now = time.time()
        for ticket, (owner, expiry) in list(self.tickets.items()):
            if expiry < now:
                del self.tickets[ticket]
        ticket = secrets.token_urlsafe(32)
        self.tickets[ticket] = (alias, now + TICKET_SECONDS)
        return ticket

    def use_ticket(self, ticket: str) -> str | None:
        """The alias this link logs in. It works once."""
        found = self.tickets.pop(ticket, None)
        if found is None or found[1] < time.time():
            return None
        return found[0]

    def new(self, alias: str) -> str:
        session_id = secrets.token_urlsafe(32)
        self.open[session_id] = (alias, time.time() + SESSION_SECONDS)
        return session_id

    def alias_for(self, session_id: str) -> str | None:
        found = self.open.get(session_id)
        if found is None:
            return None
        if found[1] < time.time():
            del self.open[session_id]
            return None
        return found[0]

    def end_all_for(self, alias: str) -> None:
        for session_id, (owner, expiry) in list(self.open.items()):
            if owner == alias:
                del self.open[session_id]


def game_of(request: Request) -> Game:
    return request.app.state.game


def sessions_of(request: Request) -> PlayerSessions:
    return request.app.state.player_sessions


def logged_in(request: Request) -> str | None:
    return sessions_of(request).alias_for(request.cookies.get(COOKIE, ""))


def require_player(request: Request) -> str:
    """The logged-in alias. POSTs must also carry our header (stops cross-site tricks)."""
    alias = logged_in(request)
    if alias is None:
        raise PlayerRefused(401, "please log in")
    if request.method != "GET" and request.headers.get(CSRF_HEADER) != "1":
        raise PlayerRefused(403, "missing player header (cross-site request?)")
    return alias


async def read_json(request: Request) -> dict[str, Any]:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise PlayerRefused(413, "request is too big")
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise PlayerRefused(400, "body must be JSON") from None
    if not isinstance(data, dict):
        raise PlayerRefused(400, "body must be a JSON object")
    return data


def text(data: dict, name: str) -> str:
    value = data.get(name, "")
    if not isinstance(value, str):
        raise PlayerRefused(400, f"{name} must be text")
    return value


def ok(result: Any = None) -> JSONResponse:
    return JSONResponse({"ok": True, "result": result})


# ---------- Pages ----------

@router.get("/login")
async def login_page(request: Request) -> Response:
    secure = request.url.scheme == "https"
    return page(request, "login.html", {"secure": secure})


@router.get("/enter/{ticket}")
async def enter(request: Request, ticket: str) -> Response:
    """ForgeRange already knows who this is, so there is no second password.

    We answer with a small page, not a redirect. The click came from another
    site, and a browser does not send a strict cookie on a redirect from there.
    """
    alias = sessions_of(request).use_ticket(ticket)
    if alias is None or alias not in game_of(request).roster():
        return page(request, "not_found.html",
                    {"what": "that log-in link (it works once, for one minute)"}, status=404)
    response = page(request, "enter.html", {"alias": alias})
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(COOKIE, sessions_of(request).new(alias), max_age=SESSION_SECONDS,
                        path="/", httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return response


@router.get("/player/{alias}")
async def player_page(request: Request, alias: str) -> Response:
    public = game_of(request).player_public(alias.strip().lower())
    if public is None:
        return page(request, "not_found.html", {"what": f"a player called {alias}"}, status=404)
    return page(request, "player.html", {"p": public, "me": logged_in(request) == public["alias"],
                                         "now": int(time.time())})


# ---------- Login ----------

@router.post("/api/player/login")
async def login(request: Request) -> Response:
    if request.headers.get(CSRF_HEADER) != "1":
        raise PlayerRefused(403, "missing player header")
    game = game_of(request)
    ip = request.client.host if request.client else ""
    # LAB TOGGLE: limit_player_logins. False = no limit on password guesses (brute-force lab).
    if game.param("limit_player_logins") and not sessions_of(request).login_limiter.allow(ip):
        raise PlayerRefused(429, "too many tries, wait a minute")
    data = await read_json(request)
    alias = text(data, "alias").strip().lower()
    player = game.roster().get(alias)
    stored = player["password_hash"] if player else ""
    if not stored or not check_password(text(data, "password"), stored):
        log.info("Failed player login for %r from %s", alias, ip)
        raise PlayerRefused(401, "wrong alias or password")
    response = ok({"alias": alias})
    response.set_cookie(COOKIE, sessions_of(request).new(alias), max_age=SESSION_SECONDS,
                        path="/", httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return response


@router.post("/api/player/logout")
async def logout(request: Request) -> Response:
    sessions_of(request).open.pop(request.cookies.get(COOKIE, ""), None)
    response = ok()
    response.delete_cookie(COOKIE, path="/")
    return response


@router.post("/api/player/password")
async def change_password(request: Request) -> Response:
    alias = require_player(request)
    data = await read_json(request)
    game = game_of(request)
    player = game.roster()[alias]
    if not check_password(text(data, "old"), player["password_hash"]):
        raise PlayerRefused(401, "your old password is wrong")
    new = text(data, "new")
    try:
        check_new_password(new)
    except GameError as err:
        raise PlayerRefused(400, str(err)) from None
    player["password_hash"] = hash_password(new)
    game.node.db.save_player(player)
    sessions_of(request).end_all_for(alias)       # log out everywhere else too
    response = ok()
    response.set_cookie(COOKIE, sessions_of(request).new(alias), max_age=SESSION_SECONDS,
                        path="/", httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return response


# ---------- JSON ----------

@router.get("/api/player/{alias}")
async def player_public(request: Request, alias: str) -> Response:
    public = game_of(request).player_public(alias.strip().lower())
    if public is None:
        raise PlayerRefused(404, "no such player")
    return ok(public)


@router.get("/api/me")
async def me(request: Request) -> Response:
    alias = require_player(request)
    game = game_of(request)
    data = game.player_private(alias)
    data["alias"] = alias
    data["address"] = game.roster()[alias]["address"]
    return ok(data)


@router.post("/api/me/link-challenge")
async def link_challenge(request: Request) -> Response:
    alias = require_player(request)
    game = game_of(request)
    return ok({"challenge": game.links.new(alias), "chain_id": game.chain.chain_id})


@router.post("/api/me/link")
async def link(request: Request) -> Response:
    """Prove you own an address by signing the challenge. Then coins can be collected to it."""
    alias = require_player(request)
    data = await read_json(request)
    game = game_of(request)
    try:
        address = game.links.use(text(data, "challenge"), alias, text(data, "pubkey").lower(),
                                 text(data, "signature").lower(), game.chain.chain_id)
    except GameError as err:
        raise PlayerRefused(400, str(err)) from None
    other = game.player_by_address(address)
    if other is not None and other["alias"] != alias:
        raise PlayerRefused(400, "that address belongs to another player")
    player = game.roster()[alias]
    player["address"] = address
    game.node.db.save_player(player)
    game.node.load_aliases()
    game.store.add_event("link", alias=alias, detail=address)
    return ok({"address": address})


@router.post("/api/game/collect")
async def collect(request: Request) -> Response:
    """No login needed: the signature from the linked wallet key is the proof."""
    data = await read_json(request)
    try:
        result = game_of(request).collect(data.get("request"), text(data, "pubkey").lower(),
                                          text(data, "signature").lower())
    except GameError as err:
        raise PlayerRefused(400, str(err)) from None
    return ok(result)


def install(app: FastAPI, game: Game) -> None:
    """Add the player pages to the web app."""
    app.state.game = game
    app.state.player_sessions = PlayerSessions()

    @app.exception_handler(PlayerRefused)
    async def refused(request: Request, err: PlayerRefused) -> Response:
        return JSONResponse({"ok": False, "error": err.message}, status_code=err.status)

    app.include_router(router)
