"""The admin site (/admin) and the admin JSON API (/admin/api/...).

Who may use it (all three must pass):
  1. Your IP is in server/admin_allow.txt. The file is read again whenever
     it changes, so the instructor can add or remove IPs at any time.
     No file = only the server itself (127.0.0.1) may use it.
  2. HTTPS (port 8443), unless the request comes from the server itself.
     Sniffing the lab network is in scope, and a token sent over plain
     HTTP would be a gift to students.
  3. The admin token (data/admin_token). The web page logs in once and
     keeps a session cookie. coinctl sends "Authorization: Bearer <token>".

Every route is `async def`, so it runs on the node's one event loop.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from admin import Admin, AdminError, Who
from web import RateLimiter, page

log = logging.getLogger("adminweb")

COOKIE = "cc_admin"
SESSION_SECONDS = 8 * 3600          # one school day
CSRF_HEADER = "x-classcoin-admin"   # cookie requests must send this (other sites can't)
MAX_BODY_BYTES = 1_000_000          # a roster CSV fits easily
LOOPBACK = ("127.0.0.1", "::1")
IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

router = APIRouter()


# ---------- The IP allowlist file ----------

class AllowList:
    """IPs and ranges allowed to use the admin site, read from a text file.

    One IP or range per line, like 192.168.50.5 or 192.168.0.0/16.
    '#' starts a comment. 0.0.0.0/0 means everyone (only while building!).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.seen_mtime: float | None = None
        self.networks: list[IpNetwork] = []
        self.problems: list[str] = []

    def _reload_if_changed(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self.seen_mtime = None
            self.networks = []
            return
        if mtime == self.seen_mtime:
            return
        self.seen_mtime = mtime
        self.networks, self.problems = parse_allowlist(self.path.read_text())
        log.info("Admin allowlist: %d entr(ies) from %s", len(self.networks), self.path)
        for problem in self.problems:
            log.warning("Admin allowlist: %s", problem)

    def allowed(self, host: str) -> bool:
        if host in LOOPBACK:
            return True      # the server itself (coinctl) is always allowed
        self._reload_if_changed()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        for network in self.networks:
            if address in network:
                return True
        return False


def parse_allowlist(text: str) -> tuple[list[IpNetwork], list[str]]:
    """Read the allowlist text. Bad lines are skipped and reported."""
    networks: list[IpNetwork] = []
    problems = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.split("#")[0].strip()
        if line == "":
            continue
        try:
            networks.append(ipaddress.ip_network(line, strict=False))
        except ValueError:
            problems.append(f"line {number}: {line!r} is not an IP or range, skipped")
    return networks, problems


# ---------- The admin token ----------

def load_or_make_token(path: Path) -> str:
    """Read data/admin_token, or make it the first time.

    Mode 640: the classcoin group can read it, so the instructor (in that
    group) can run coinctl. Nobody else can.
    """
    if path.exists():
        token = path.read_text().strip()
        if len(token) >= 24:
            return token
        raise RuntimeError(f"{path} is too short. Delete it to get a new one.")
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    log.info("Made a new admin token in %s", path)
    return token


class AdminAuth:
    """Checks the allowlist, HTTPS, the token and sessions."""

    def __init__(self, token: str, allowlist: AllowList, require_https: bool) -> None:
        self.token = token
        self.allowlist = allowlist
        self.require_https = require_https
        self.sessions: dict[str, float] = {}      # session id -> expiry time
        self.login_limiter = RateLimiter(5, 60)   # 5 tries a minute per IP

    def token_ok(self, presented: str) -> bool:
        return hmac.compare_digest(presented.encode(), self.token.encode())

    def new_session(self) -> str:
        session_id = secrets.token_urlsafe(32)
        self.sessions[session_id] = time.time() + SESSION_SECONDS
        return session_id

    def session_ok(self, session_id: str) -> bool:
        expiry = self.sessions.get(session_id)
        if expiry is None:
            return False
        if expiry < time.time():
            del self.sessions[session_id]
            return False
        return True


class AdminRefused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def check_place(request: Request) -> None:
    """Steps 1 and 2: allowed IP, and HTTPS unless from the server itself."""
    auth: AdminAuth = request.app.state.admin_auth
    ip = client_ip(request)
    if not auth.allowlist.allowed(ip):
        raise AdminRefused(403, f"{ip} is not on the admin allowlist (server/admin_allow.txt)")
    if auth.require_https and request.url.scheme != "https" and ip not in LOOPBACK:
        raise AdminRefused(403, "the admin site works only over HTTPS (port 8443)")


def check_admin(request: Request) -> Who:
    """All three steps. Returns who is acting, for the log."""
    check_place(request)
    auth: AdminAuth = request.app.state.admin_auth
    ip = client_ip(request)
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer "):
        if auth.token_ok(header[len("Bearer "):].strip()):
            return Who("coinctl", ip)
        raise AdminRefused(401, "wrong admin token")
    if not auth.session_ok(request.cookies.get(COOKIE, "")):
        raise AdminRefused(401, "please log in")
    if request.method != "GET" and request.headers.get(CSRF_HEADER) != "1":
        raise AdminRefused(403, "missing admin header (cross-site request?)")
    return Who("web", ip)


def admin_of(request: Request) -> Admin:
    return request.app.state.admin


async def read_json(request: Request) -> dict[str, Any]:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise AdminRefused(413, "request is too big")
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise AdminRefused(400, "body must be JSON") from None
    if not isinstance(data, dict):
        raise AdminRefused(400, "body must be a JSON object")
    return data


def text_field(data: dict, name: str, default: str = "") -> str:
    value = data.get(name, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise AdminRefused(400, f"{name} must be text")
    return str(value)


def ok(data: Any = None) -> JSONResponse:
    return JSONResponse({"ok": True, "result": data})


# ---------- The page ----------

@router.get("/admin")
async def admin_page(request: Request) -> Response:
    try:
        check_place(request)
    except AdminRefused as err:
        return page(request, "admin_refused.html", {"reason": err.message}, status=err.status)
    return page(request, "admin.html", {})


# ---------- Login ----------

@router.post("/admin/api/login")
async def login(request: Request) -> Response:
    check_place(request)
    auth: AdminAuth = request.app.state.admin_auth
    if not auth.login_limiter.allow(client_ip(request)):
        raise AdminRefused(429, "too many tries, wait a minute")
    data = await read_json(request)
    if not auth.token_ok(text_field(data, "token")):
        log.warning("Failed admin login from %s", client_ip(request))
        raise AdminRefused(401, "wrong admin token")
    session_id = auth.new_session()
    admin_of(request)._log(Who("web", client_ip(request)), "login")
    response = ok()
    response.set_cookie(COOKIE, session_id, max_age=SESSION_SECONDS, path="/admin",
                        httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return response


@router.post("/admin/api/logout")
async def logout(request: Request) -> Response:
    auth: AdminAuth = request.app.state.admin_auth
    auth.sessions.pop(request.cookies.get(COOKIE, ""), None)
    response = ok()
    response.delete_cookie(COOKIE, path="/admin")
    return response


@router.get("/admin/api/whoami")
async def whoami(request: Request) -> Response:
    return ok({"who": check_admin(request).name})


# ---------- Status and log ----------

@router.get("/admin/api/status")
async def status(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).status())


@router.get("/admin/api/log")
async def admin_log(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).log_view())


# ---------- Live params and schedules ----------

@router.get("/admin/api/params")
async def get_params(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).params_view())


@router.post("/admin/api/params")
async def set_params(request: Request) -> Response:
    who = check_admin(request)
    changes = (await read_json(request)).get("changes")
    if not isinstance(changes, dict):
        raise AdminRefused(400, "send {\"changes\": {\"name\": \"value\"}}")
    return ok({"txid": admin_of(request).set_params(changes, who)})


@router.get("/admin/api/schedules")
async def get_schedules(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).schedules_view())


@router.post("/admin/api/schedules")
async def add_schedule(request: Request) -> Response:
    who = check_admin(request)
    data = await read_json(request)
    changes = data.get("changes")
    start_at = data.get("start_at")
    end_at = data.get("end_at")
    if not isinstance(changes, dict) or not isinstance(start_at, int):
        raise AdminRefused(400, "send changes, start_at (unix time) and optional end_at")
    if end_at is not None and not isinstance(end_at, int):
        raise AdminRefused(400, "end_at must be a unix time or null")
    schedule_id = admin_of(request).schedule(changes, start_at, end_at,
                                             text_field(data, "note"), who)
    return ok({"id": schedule_id})


@router.post("/admin/api/schedules/{schedule_id}/cancel")
async def cancel_schedule(request: Request, schedule_id: int) -> Response:
    who = check_admin(request)
    admin_of(request).cancel_schedule(schedule_id, who)
    return ok()


@router.post("/admin/api/pause")
async def pause(request: Request) -> Response:
    who = check_admin(request)
    paused = (await read_json(request)).get("paused")
    if not isinstance(paused, bool):
        raise AdminRefused(400, "send {\"paused\": true} or false")
    admin_of(request).set_paused(paused, who)
    return ok()


# ---------- Rigs ----------

@router.get("/admin/api/rigs")
async def get_rigs(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).rigs_view())


@router.post("/admin/api/rigs")
async def add_rig(request: Request) -> Response:
    who = check_admin(request)
    data = await read_json(request)
    key = admin_of(request).add_rig(text_field(data, "rig_id"),
                                    text_field(data, "rig_class", "dedicated"),
                                    text_field(data, "city_system"), who)
    return ok({"key": key})


@router.post("/admin/api/rigs/{rig_id}")
async def update_rig(request: Request, rig_id: str) -> Response:
    who = check_admin(request)
    fields = (await read_json(request)).get("fields")
    if not isinstance(fields, dict):
        raise AdminRefused(400, "send {\"fields\": {\"name\": \"value\"}}")
    admin_of(request).update_rig(rig_id, fields, who)
    return ok()


@router.post("/admin/api/rigs/{rig_id}/key")
async def rotate_rig_key(request: Request, rig_id: str) -> Response:
    who = check_admin(request)
    return ok({"key": admin_of(request).rotate_rig_key(rig_id, who)})


@router.post("/admin/api/rigs/{rig_id}/remove")
async def remove_rig(request: Request, rig_id: str) -> Response:
    who = check_admin(request)
    admin_of(request).remove_rig(rig_id, who)
    return ok()


@router.post("/admin/api/kick")
async def kick(request: Request) -> Response:
    who = check_admin(request)
    data = await read_json(request)
    count = admin_of(request).kick(text_field(data, "rig_id"), text_field(data, "ip"), who)
    return ok({"sessions": count})


@router.get("/admin/api/bans")
async def get_bans(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).bans_view())


@router.post("/admin/api/ban")
async def ban(request: Request) -> Response:
    who = check_admin(request)
    data = await read_json(request)
    count = admin_of(request).ban(text_field(data, "ip"), text_field(data, "reason"), who)
    return ok({"sessions": count})


@router.post("/admin/api/unban")
async def unban(request: Request) -> Response:
    who = check_admin(request)
    admin_of(request).unban(text_field(await read_json(request), "ip"), who)
    return ok()


def join_command(request: Request, code: str) -> str:
    """The one line to run on the Pi."""
    host = request.app.state.public_host or request.url.hostname
    return f"curl -fsS http://{host}:{request.app.state.http_port}/join/{code} | sudo bash"


@router.post("/admin/api/rigs/{rig_id}/join")
async def rig_join_code(request: Request, rig_id: str) -> Response:
    """A one-time code: the Pi trades it for its key, so nobody copies a key by hand."""
    who = check_admin(request)
    data = await read_json(request)
    code = request.app.state.join_codes.new(rig_id, text_field(data, "rig_class", "dedicated"),
                                            text_field(data, "city_system"), who)
    return ok({"code": code, "command": join_command(request, code)})


# ---------- Limited tokens for other programs ----------

@router.get("/admin/api/tokens")
async def get_tokens(request: Request) -> Response:
    check_admin(request)
    return ok(request.app.state.api_tokens.view())


@router.post("/admin/api/tokens")
async def add_token(request: Request) -> Response:
    who = check_admin(request)
    data = await read_json(request)
    scopes = data.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        raise AdminRefused(400, "scopes must be a list, like [\"read\"]")
    return ok({"token": request.app.state.api_tokens.add(text_field(data, "name"), scopes, who)})


@router.post("/admin/api/tokens/{name}/remove")
async def remove_token(request: Request, name: str) -> Response:
    who = check_admin(request)
    request.app.state.api_tokens.remove(name, who)
    return ok()


# ---------- Players ----------

@router.get("/admin/api/players")
async def get_players(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).players_view())


@router.post("/admin/api/players")
async def add_player(request: Request) -> Response:
    who = check_admin(request)
    data = await read_json(request)
    admin_of(request).add_player(text_field(data, "alias"), text_field(data, "first"),
                                 text_field(data, "last"), text_field(data, "address"), who)
    return ok()


@router.post("/admin/api/players/import")
async def import_players(request: Request) -> Response:
    who = check_admin(request)
    return ok(admin_of(request).import_roster(text_field(await read_json(request), "csv"), who))


@router.get("/admin/api/players/export")
async def export_players(request: Request) -> Response:
    who = check_admin(request)
    return ok({"csv": admin_of(request).export_roster(who)})


@router.post("/admin/api/players/{alias}/remove")
async def remove_player(request: Request, alias: str) -> Response:
    who = check_admin(request)
    admin_of(request).remove_player(alias, who)
    return ok()


@router.post("/admin/api/players/{alias}/alias")
async def rename_player(request: Request, alias: str) -> Response:
    who = check_admin(request)
    admin_of(request).rename_player(alias, text_field(await read_json(request), "new"), who)
    return ok()


@router.post("/admin/api/players/{alias}/password")
async def player_password(request: Request, alias: str) -> Response:
    who = check_admin(request)
    return ok({"password": admin_of(request).set_password(alias, who)})


@router.post("/admin/api/players/{alias}/shield")
async def player_shield(request: Request, alias: str) -> Response:
    who = check_admin(request)
    minutes = (await read_json(request)).get("minutes")
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        raise AdminRefused(400, "send {\"minutes\": 120} (0 = remove the shield)")
    return ok({"until": admin_of(request).set_shield(alias, minutes, who)})


@router.post("/admin/api/passwords")
async def passwords_for_new(request: Request) -> Response:
    who = check_admin(request)
    return ok(admin_of(request).passwords_for_new_players(who))


@router.post("/admin/api/flags/rotate")
async def rotate_flags(request: Request) -> Response:
    who = check_admin(request)
    admin_of(request).rotate_flag_secret(who)
    return ok()


@router.post("/admin/api/players/{alias}/address")
async def set_player_address(request: Request, alias: str) -> Response:
    who = check_admin(request)
    address = text_field(await read_json(request), "address")
    admin_of(request).set_player_address(alias, address, who)
    return ok()


# ---------- Coins, snapshots, reset ----------

@router.post("/admin/api/airdrop")
async def airdrop(request: Request) -> Response:
    who = check_admin(request)
    data = await read_json(request)
    txid = admin_of(request).airdrop(text_field(data, "to"), text_field(data, "amount"),
                                     text_field(data, "memo"), who)
    return ok({"txid": txid})


@router.get("/admin/api/snapshots")
async def get_snapshots(request: Request) -> Response:
    check_admin(request)
    return ok(admin_of(request).snapshots_view())


@router.post("/admin/api/snapshot")
async def snapshot(request: Request) -> Response:
    who = check_admin(request)
    name = admin_of(request).snapshot(text_field(await read_json(request), "name"), who)
    return ok({"name": name})


@router.post("/admin/api/restore")
async def restore(request: Request) -> Response:
    who = check_admin(request)
    admin_of(request).restore(text_field(await read_json(request), "name"), who)
    return ok()


@router.post("/admin/api/reset")
async def reset(request: Request) -> Response:
    who = check_admin(request)
    chain_id = admin_of(request).reset(text_field(await read_json(request), "confirm"), who)
    return ok({"chain_id": chain_id})


# ---------- Plug into the web app ----------

def install(app: FastAPI, admin: Admin, auth: AdminAuth) -> None:
    """Add the admin site to the web app (both the HTTP and the HTTPS listener)."""
    app.state.admin = admin
    app.state.admin_auth = auth

    @app.exception_handler(AdminRefused)
    async def refused(request: Request, err: AdminRefused) -> Response:
        return JSONResponse({"ok": False, "error": err.message}, status_code=err.status)

    @app.exception_handler(AdminError)
    async def admin_error(request: Request, err: AdminError) -> Response:
        return JSONResponse({"ok": False, "error": str(err)}, status_code=400)

    app.include_router(router)
