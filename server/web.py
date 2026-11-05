"""The web site (port 8080): projector dashboard, block explorer, and files for the Pis.

Every route is `async def`. That keeps it on the node's one event loop,
so a web page never reads the chain from another thread.

Live updates use Server-Sent Events (SSE): the browser opens /events and
the server keeps writing small text messages down that one connection.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import explorer
import tx as txmod
from node import Node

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
}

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
    context["chain_id"] = node.chain.chain_id
    return templates.TemplateResponse(request, name, context, status_code=status)


def not_found(request: Request, what: str) -> Response:
    return page(request, "not_found.html", {"what": what}, status=404)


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


def pi_file(name: str) -> Response:
    """Send one install file as plain text (curl -O saves it with this name)."""
    return FileResponse(PI_FILES[name], media_type="text/plain; charset=utf-8", filename=name)


# ---------- JSON API (/api/...) ----------

@router.get("/api/dashboard")
async def api_dashboard(request: Request) -> Response:
    return JSONResponse(node_of(request).dashboard())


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
            yield sse_message(event, data)
    finally:
        node.feed.unsubscribe(queue)


# ---------- The app ----------

def make_web_app(node: Node) -> FastAPI:
    """Build the web site for one node."""
    # No /docs: FastAPI's docs page loads files from a CDN, and we are air-gapped.
    app = FastAPI(title=f"{node.coin_name} web", docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.node = node
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    app.include_router(router)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response

    return app
