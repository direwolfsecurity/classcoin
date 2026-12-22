"""The module API: what other programs (ForgeRange, the service checker) may do here.

  GET  /module/v1/info                     read     name, look, ports, chain id
  GET  /module/v1/status                   read     healthy or not, one line per rig
  GET  /module/v1/players                  read     aliases and wallet addresses (no real names)
  PUT  /module/v1/players                  players  the whole roster: adds and updates, never deletes
  POST /module/v1/players/{alias}/enter    players  a one-time link that logs this player in
  POST /module/v1/rigs/join                rigs     one line that sets up a Pi (works once)
  POST /module/v1/rigs/{rig_id}/health     rigs or pause    {"ok": false} pauses the rig

Every request needs "Authorization: Bearer <limited token>" (coinctl token add),
an IP on the admin allowlist, and HTTPS. ClassCoin works fine with nobody here.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response

import adminweb
from access import ApiTokens, JoinCodes
from admin import Admin, AdminError, Who
from web import RateLimiter

log = logging.getLogger("moduleapi")

API_VERSION = 1
PLAYERS_MAX = 2000
router = APIRouter()


def require(request: Request, *scopes: str) -> Who:
    """The caller must have at least ONE of these scopes."""
    adminweb.check_place(request)
    ip = adminweb.client_ip(request)
    header = request.headers.get("authorization", "")
    found = None
    if header.startswith("Bearer "):
        found = request.app.state.api_tokens.check(header[len("Bearer "):].strip())
    if found is None:
        if not request.app.state.module_limiter.allow(ip):
            raise adminweb.AdminRefused(429, "too many wrong tokens, wait a minute")
        raise adminweb.AdminRefused(401, "wrong or missing token")
    name, allowed = found
    if not allowed.intersection(scopes):
        raise adminweb.AdminRefused(403, f"this token needs the scope: {' or '.join(scopes)}")
    return Who(f"token {name}", ip)


@router.get("/module/v1/info")
async def info(request: Request) -> Response:
    require(request, "read")
    node = request.app.state.node
    return JSONResponse({
        "module": "classcoin", "api": API_VERSION,
        "resource": node.skin.resource, "unit": node.skin.unit, "symbol": node.skin.symbol,
        "chain_id": node.chain.chain_id, "https_port": request.app.state.https_port,
        "pool_port": node.pool.port(),
    })


@router.get("/module/v1/status")
async def status(request: Request) -> Response:
    require(request, "read")
    admin: Admin = request.app.state.admin
    rigs = []
    for rig in admin.rigs_view():
        state = "online" if rig["online"] else "offline"
        if rig["paused"]:
            state = "paused"
        elif rig["health_paused"]:
            state = "paused by a service check"
        rigs.append({"name": rig["rig_id"], "state": state})
    now = admin.status()
    return JSONResponse({
        "healthy": not now["network_paused"], "paused": now["network_paused"],
        "height": now["height"], "players": now["players"], "items": rigs,
    })


@router.get("/module/v1/players")
async def get_players(request: Request) -> Response:
    require(request, "read")
    admin: Admin = request.app.state.admin
    players = [{"alias": p["alias"], "address": p["address"]} for p in admin.db.all_players()]
    return JSONResponse({"players": players})


@router.put("/module/v1/players")
async def put_players(request: Request) -> Response:
    who = require(request, "players")
    players = (await adminweb.read_json(request)).get("players")
    if not isinstance(players, list) or len(players) > PLAYERS_MAX:
        raise adminweb.AdminRefused(400, f"send {{\"players\": [...]}}, at most {PLAYERS_MAX}")
    if not all(isinstance(item, dict) for item in players):
        raise adminweb.AdminRefused(400, "each player must look like {\"alias\": \"jsmith\"}")
    return JSONResponse(request.app.state.admin.sync_players(players, who))


@router.post("/module/v1/players/{alias}/enter")
async def enter_link(request: Request, alias: str) -> Response:
    who = require(request, "players")
    alias = alias.strip().lower()
    admin: Admin = request.app.state.admin
    if admin._find_player(alias) is None:
        raise adminweb.AdminRefused(404, f"no player called {alias}")
    ticket = request.app.state.player_sessions.new_ticket(alias)
    log.info("Log-in link for %s, asked by %s.", alias, who.name)
    return JSONResponse({"path": f"/enter/{ticket}"})


@router.post("/module/v1/rigs/join")
async def rig_join(request: Request) -> Response:
    who = require(request, "rigs")
    data = await adminweb.read_json(request)
    codes: JoinCodes = request.app.state.join_codes
    code = codes.new(adminweb.text_field(data, "rig_id"),
                     adminweb.text_field(data, "rig_class", "dedicated"),
                     adminweb.text_field(data, "city_system"), who)
    return JSONResponse({"code": code, "path": f"/join/{code}",
                         "command": adminweb.join_command(request, code)})


@router.post("/module/v1/rigs/{rig_id}/health")
async def rig_health(request: Request, rig_id: str) -> Response:
    who = require(request, "rigs", "pause")
    works = (await adminweb.read_json(request)).get("ok")
    if not isinstance(works, bool):
        raise adminweb.AdminRefused(400, "send {\"ok\": true} or false")
    try:
        changed = request.app.state.admin.set_health_pause(rig_id, not works, who)
    except AdminError as err:
        raise adminweb.AdminRefused(404, str(err)) from None
    return JSONResponse({"rig_id": rig_id, "paused": not works, "changed": changed})


def install(app: FastAPI, tokens: ApiTokens) -> None:
    """Add the module API to the web app. Call after adminweb.install()."""
    app.state.api_tokens = tokens
    app.state.module_limiter = RateLimiter(20, 60)
    app.include_router(router)
