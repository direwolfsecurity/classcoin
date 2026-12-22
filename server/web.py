"""The web site (port 8080): projector dashboard, block explorer, and files for the Pis.

Every route is `async def`. That keeps it on the node's one event loop,
so a web page never reads the chain from another thread.

Live updates use Server-Sent Events (SSE): the browser opens /events and
the server keeps writing small text messages down that one connection.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, RedirectResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import explorer
import tx as txmod
import skin as skinmod
from node import CLOSE_EVENT, Node, SubmitError

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
KEEPALIVE_SECONDS = 15       # send a comment line this often so proxies keep the stream open
BLOCKS_PER_PAGE = 50
ADDRESS_TXS_SHOWN = 200

# Files a Pi downloads to install the miner (see miner/install.sh).
PI_FILES = {
    "miner.py": ROOT / "miner" / "miner.py",
    "install.sh": ROOT / "miner" / "install.sh",
    "classcoin-miner.service": ROOT / "systemd" / "classcoin-miner.service",
    # Only used on a Pi with a small screen.
    "screen.py": ROOT / "miner" / "screen.py",
    "classcoin-screen.service": ROOT / "systemd" / "classcoin-screen.service",
}

WALLET_FILE = ROOT / "wallet" / "wallet.py"
MAX_TX_BODY_BYTES = 8192        # a signed tx is far smaller
SUBMITS_PER_MINUTE = 30         # per IP address, for POST /api/tx

# Every page gets these headers. The CSP means the browser only runs our
# own files: no scripts from other sites, no inline scripts. That blocks
# most cross-site scripting, and it also proves we use no CDNs.
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                "img-src 'self' data:; connect-src 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

router = APIRouter()
templates = Jinja2Templates(directory=str(HERE / "templates"))


# ---------- Template helpers ----------

def show_time(timestamp: int | None) -> str:
    """A unix time as local date and time, like 2026-11-05 13:02:11."""
    if not timestamp:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def show_hashrate(hashes_per_second: float) -> str:
    """Hashes per second with a unit, like 3.2 MH/s."""
    units = ["H/s", "kH/s", "MH/s", "GH/s", "TH/s"]
    value = hashes_per_second
    unit = 0
    while value >= 1000 and unit < len(units) - 1:
        value = value / 1000
        unit += 1
    return f"{value:.1f} {units[unit]}"


def show_number(value: float) -> str:
    """A friendly number with commas."""
    if value >= 100:
        return f"{value:,.0f}"
    return f"{value:,.2f}"


templates.env.filters["coins"] = txmod.format_coins
templates.env.filters["when"] = show_time
templates.env.filters["hashrate"] = show_hashrate
templates.env.filters["number"] = show_number


def node_of(request: Request) -> Node:
    """The Node this app serves."""
    return request.app.state.node


def page(request: Request, name: str, context: dict[str, Any], status: int = 200) -> Response:
    """Render one HTML template."""
    node = node_of(request)
    context["coin_name"] = node.coin_name
    context["skin"] = node.skin
    context["chain_id"] = node.chain.chain_id
    return templates.TemplateResponse(request, name, context, status_code=status)


def not_found(request: Request, what: str) -> Response:
    return page(request, "not_found.html", {"what": what}, status=404)


class RateLimiter:
    """Allow at most `limit` actions per `seconds` from one IP address."""

    def __init__(self, limit: int, seconds: float) -> None:
        self.limit = limit
        self.seconds = seconds
        self.recent: dict[str, deque] = {}

    def allow(self, who: str, now: float | None = None) -> bool:
        if now is None:
            now = time.monotonic()
        times = self.recent.setdefault(who, deque())
        while times and now - times[0] > self.seconds:
            times.popleft()
        if len(times) >= self.limit:
            return False
        times.append(now)
        if len(self.recent) > 10_000:
            self._forget_quiet(now)
        return True

    def _forget_quiet(self, now: float) -> None:
        """Drop IPs with nothing recent, so memory can't grow forever."""
        for who in list(self.recent):
            times = self.recent[who]
            if not times or now - times[-1] > self.seconds:
                del self.recent[who]


# ---------- HTML pages ----------

@router.get("/")
async def dashboard_page(request: Request) -> Response:
    return page(request, "dashboard.html", {})


@router.get("/blocks")
async def blocks_page(request: Request, before: int | None = Query(None, ge=1)) -> Response:
    node = node_of(request)
    blocks = explorer.latest_blocks(node.chain, BLOCKS_PER_PAGE, before)
    older = None
    if blocks and blocks[-1]["height"] > 0:
        older = blocks[-1]["height"]
    return page(request, "blocks.html", {"blocks": blocks, "older": older})


@router.get("/block/{height_or_hash}")
async def block_page(request: Request, height_or_hash: str) -> Response:
    node = node_of(request)
    entry = explorer.find_block(node.chain, height_or_hash)
    if entry is None:
        return not_found(request, f"block {height_or_hash}")
    return page(request, "block.html", {"b": explorer.block_detail(node.chain, entry)})


@router.get("/tx/{txid}")
async def tx_page(request: Request, txid: str) -> Response:
    info = node_of(request).tx_info(txid)
    if info is None:
        return not_found(request, f"transaction {txid}")
    return page(request, "tx.html", {"t": info})


@router.get("/address/{address}")
async def address_page(request: Request, address: str) -> Response:
    info = node_of(request).address_info(address, limit=ADDRESS_TXS_SHOWN, newest_first=True)
    if info is None:
        return not_found(request, f"address {address}")
    return page(request, "address.html", {"a": info})


@router.get("/wallet")
async def wallet_page(request: Request) -> Response:
    return page(request, "wallet.html", {})


@router.get("/wallet/selftest")
async def wallet_selftest_page(request: Request) -> Response:
    return page(request, "selftest.html", {})


@router.get("/mempool")
async def mempool_page(request: Request) -> Response:
    return page(request, "mempool.html", {"txs": node_of(request).mempool_view()})


@router.get("/search")
async def search(request: Request, q: str = "") -> Response:
    """Jump to a block height, block hash, txid or address."""
    node = node_of(request)
    text = q.strip().lower()[:100]
    if text.isdigit() and explorer.find_block(node.chain, text) is not None:
        return RedirectResponse(f"/block/{text}", status_code=303)
    if txmod.is_hex(text, 64):
        if node.chain.get(text) is not None:
            return RedirectResponse(f"/block/{text}", status_code=303)
        if node.tx_info(text) is not None:
            return RedirectResponse(f"/tx/{text}", status_code=303)
    if txmod.is_address(text):
        return RedirectResponse(f"/address/{text}", status_code=303)
    game = getattr(request.app.state, "game", None)
    if game is not None and text in game.roster():
        return RedirectResponse(f"/player/{text}", status_code=303)
    return not_found(request, f"anything called {q[:100]}")


# ---------- Files for the Pis ----------

@router.get("/miner.py")
async def file_miner(request: Request) -> Response:
    return pi_file("miner.py")


@router.get("/install.sh")
async def file_install(request: Request) -> Response:
    return pi_file("install.sh")


@router.get("/classcoin-miner.service")
async def file_service(request: Request) -> Response:
    return pi_file("classcoin-miner.service")


@router.get("/screen.py")
async def file_screen(request: Request) -> Response:
    return pi_file("screen.py")


@router.get("/classcoin-screen.service")
async def file_screen_service(request: Request) -> Response:
    return pi_file("classcoin-screen.service")


@router.get("/ca.crt")
async def file_ca_cert(request: Request) -> Response:
    """The classroom CA certificate. It is public: install it to trust our HTTPS."""
    ca_file = request.app.state.ca_file
    if ca_file is None or not ca_file.exists():
        return JSONResponse({"error": "no classroom CA yet"}, status_code=404)
    return FileResponse(ca_file, media_type="application/x-x509-ca-cert",
                        filename="classcoin-ca.crt")


@router.get("/wheels/")
async def wheels_index(request: Request) -> Response:
    """A plain list of links. `pip install --find-links` reads it."""
    lines = ["<!doctype html><title>wheels</title>"]
    for name in wheel_names(request.app.state.wheels_dir):
        lines.append(f'<a href="/wheels/{name}">{name}</a><br>')
    return HTMLResponse("\n".join(lines))


@router.get("/wheels/{name}")
async def wheel_file(request: Request, name: str) -> Response:
    # Only names from the folder listing: no "../" tricks to read other files.
    if name not in wheel_names(request.app.state.wheels_dir):
        return JSONResponse({"error": "no such file"}, status_code=404)
    return FileResponse(request.app.state.wheels_dir / name,
                        media_type="application/octet-stream", filename=name)


def wheel_names(folder: Path | None) -> list[str]:
    """Wheel files we offer (made by wallet/fetch_wheels.sh)."""
    if folder is None or not folder.is_dir():
        return []
    names = []
    for path in sorted(folder.iterdir()):
        if path.is_file() and path.name.endswith(".whl"):
            names.append(path.name)
    return names


@router.get("/wallet.py")
async def file_wallet(request: Request) -> Response:
    return FileResponse(WALLET_FILE, media_type="text/plain; charset=utf-8",
                        filename="wallet.py")


def pi_file(name: str) -> Response:
    """Send one install file as plain text (curl -O saves it with this name)."""
    return FileResponse(PI_FILES[name], media_type="text/plain; charset=utf-8", filename=name)


# ---------- JSON API (/api/...) ----------

@router.get("/api/dashboard")
async def api_dashboard(request: Request) -> Response:
    return JSONResponse(node_of(request).dashboard())


@router.get("/skin.css")
async def skin_css(request: Request) -> Response:
    """The skin's colors. Loaded after style.css, so these win."""
    return Response(skinmod.skin_css(node_of(request).skin), media_type="text/css")


@router.get("/api/skin")
async def api_skin(request: Request) -> Response:
    return JSONResponse(node_of(request).skin.words())


@router.get("/api/info")
async def api_info(request: Request) -> Response:
    """What a wallet needs before it signs: chain id, min fee, limits."""
    node = node_of(request)
    min_fee = node.chain.params.get("min_fee")
    return JSONResponse({
        "coin_name": node.coin_name,
        "resource": node.skin.resource,
        "symbol": node.skin.symbol,
        "unit": node.skin.unit,
        "rb_reference_cents": node.skin.rb_reference_cents,
        "chain_id": node.chain.chain_id,
        "height": node.chain.height,
        "min_fee": min_fee,
        "min_fee_coins": txmod.format_coins(min_fee),
        "base_units_per_coin": txmod.COIN,
        "memo_max": txmod.MEMO_MAX,
        "message_max": txmod.MESSAGE_MAX,
        "https_port": request.app.state.https_port,   # None = no HTTPS yet
    })


@router.post("/api/tx")
async def api_submit_tx(request: Request) -> Response:
    """Anyone may send a SIGNED tx, like broadcasting on Bitcoin.

    The node checks it exactly like a block would. No signature, no coins moved.
    """
    who = request.client.host if request.client else "?"
    if not request.app.state.submit_limiter.allow(who):
        return JSONResponse({"error": "too many transactions, wait a minute"}, status_code=429)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_TX_BODY_BYTES:
            return JSONResponse({"error": "body is too big"}, status_code=413)
    try:
        data = json.loads(body)
    except ValueError:
        return JSONResponse({"error": "body must be one signed tx as JSON"}, status_code=400)
    try:
        txid = node_of(request).submit_tx(data)
    except SubmitError as err:
        return JSONResponse({"error": f"tx refused: {err}"}, status_code=400)
    return JSONResponse({"txid": txid, "status": "pending"})


@router.get("/api/wallet-selftest")
async def api_wallet_selftest(request: Request) -> Response:
    return JSONResponse(wallet_selftest_vectors())


def wallet_selftest_vectors() -> dict[str, Any]:
    """Answers computed by the SERVER's code. The browser must get the same.

    Ed25519 signatures are deterministic: same key + same bytes = same signature.
    The key here is a public TEST key. Never use it for real coins.
    """
    seed = hashlib.sha256(b"classcoin wallet self-test key").hexdigest()
    key = txmod.private_key_from_hex(seed)
    pub = txmod.pubkey_hex(key)
    chain_id = "0123456789abcdef"
    tricky_memo = 'Привет, ñ ☃ 😀 "quotes" \\ back \x7f \u2028 \t'
    txs = []
    for amount, memo in ((150_000_000, "lunch"), (2**60 + 7, tricky_memo)):
        t = txmod.Transaction(txmod.TRANSFER, pub, "cc" + "ab" * 20, amount, 1_000_000, 3, memo)
        signed = txmod.sign_tx(t, key, chain_id)
        # JavaScript numbers lose digits above 2**53, so amounts also come as text.
        txs.append({"tx": signed.to_dict(), "amount_text": str(amount), "fee_text": str(t.fee),
                    "canonical": t.canonical_bytes().decode("ascii"), "txid": t.txid()})
    message = "rosenbank-link:1234567890:9f3a\nline two ☃"
    game_request = {"action": "collect", "address": txmod.address_from_pubkey(pub),
                    "time": 1793900000}
    return {
        "seed": seed,
        "pubkey": pub,
        "address": txmod.address_from_pubkey(pub),
        "chain_id": chain_id,
        "txs": txs,
        "message": message,
        "message_signature": txmod.sign_message(key, message, chain_id),
        "game_request": game_request,
        "game_request_json": json.dumps(game_request, sort_keys=True, separators=(",", ":")),
        "game_signature": txmod.sign_game_request(key, game_request, chain_id),
        "coins": [["0", 0], ["1.5", 150_000_000], ["0.00000001", 1], ["12345", 12345 * txmod.COIN]],
    }


@router.get("/api/stats")
async def api_stats(request: Request) -> Response:
    return JSONResponse(explorer.chain_stats(node_of(request).chain))


@router.get("/api/blocks")
async def api_blocks(request: Request, before: int | None = Query(None, ge=1),
                     limit: int = Query(20, ge=1, le=100)) -> Response:
    return JSONResponse(explorer.latest_blocks(node_of(request).chain, limit, before))


@router.get("/api/block/{height_or_hash}")
async def api_block(request: Request, height_or_hash: str) -> Response:
    node = node_of(request)
    entry = explorer.find_block(node.chain, height_or_hash)
    if entry is None:
        return JSONResponse({"error": "block not found"}, status_code=404)
    return JSONResponse(explorer.block_detail(node.chain, entry))


@router.get("/api/tx/{txid}")
async def api_tx(request: Request, txid: str) -> Response:
    info = node_of(request).tx_info(txid)
    if info is None:
        return JSONResponse({"error": "transaction not found"}, status_code=404)
    return JSONResponse(info)


@router.get("/api/address/{address}")
async def api_address(request: Request, address: str,
                      since_height: int = Query(0, ge=0)) -> Response:
    info = node_of(request).address_info(address, since_height)
    if info is None:
        return JSONResponse({"error": "not a valid address"}, status_code=404)
    return JSONResponse(info)


@router.get("/api/mempool")
async def api_mempool(request: Request) -> Response:
    return JSONResponse(node_of(request).mempool_view())


@router.get("/api/rigs")
async def api_rigs(request: Request) -> Response:
    return JSONResponse(node_of(request).rig_map())


# ---------- Live updates (Server-Sent Events) ----------

def sse_message(event: str, data: dict[str, Any]) -> str:
    """One SSE message. On the wire it looks like:

    event: block
    data: {"height": 12, ...}
    (blank line)
    """
    text = json.dumps(data, separators=(",", ":"), allow_nan=False)
    return f"event: {event}\ndata: {text}\n\n"


@router.get("/events")
async def live_events(request: Request) -> Response:
    node = node_of(request)
    queue = node.feed.subscribe()
    if queue is None:
        return JSONResponse({"error": "too many live viewers, try again later"},
                            status_code=503)
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(event_stream(node, queue), media_type="text/event-stream",
                             headers=headers)


async def event_stream(node: Node, queue: asyncio.Queue):
    """Write events to one browser until it goes away."""
    try:
        yield "retry: 3000\n\n"   # if the stream breaks, the browser retries after 3 s
        yield sse_message("hello", {"chain_id": node.chain.chain_id})
        while True:
            try:
                event, data = await asyncio.wait_for(queue.get(), KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"   # a line starting with ":" is a comment
                continue
            if event == CLOSE_EVENT:
                return             # the server is shutting down: end politely
            yield sse_message(event, data)
    finally:
        node.feed.unsubscribe(queue)


# ---------- The app ----------

def make_web_app(node: Node, https_port: int | None = None, ca_file: Path | None = None,
                 wheels_dir: Path | None = None) -> FastAPI:
    """Build the web site for one node.

    https_port: where the HTTPS copy of the site listens (the wallet needs it).
    ca_file: the classroom CA certificate, offered at /ca.crt.
    wheels_dir: Python libraries for `wallet.py install`, offered at /wheels/.
    """
    # No /docs: FastAPI's docs page loads files from a CDN, and we are air-gapped.
    app = FastAPI(title=f"{node.coin_name} web", docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.node = node
    app.state.submit_limiter = RateLimiter(SUBMITS_PER_MINUTE, 60)
    app.state.https_port = https_port
    app.state.http_port = 8080      # classcoind sets the real one
    app.state.public_host = ""      # how Pis and students reach us (classcoind sets it)
    app.state.ca_file = ca_file
    app.state.wheels_dir = wheels_dir
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    app.include_router(router)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response

    return app
