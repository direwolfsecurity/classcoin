"""The Node API (port 8332): JSON for other services, like the optional Rosenbank.

ClassCoin runs fine with no clients. If api_clients.toml is missing,
this port is never opened.

Every request needs:   Authorization: Bearer <key>
Each client has scopes:  read   = look at blocks, txs, addresses, mempool
                         submit = send a fully signed tx
The node NEVER holds a client's private keys. Clients sign their own txs.
Every response includes chain_id, so a client can notice a reset.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

import explorer
from node import Node, SubmitError

log = logging.getLogger("nodeapi")

SCOPES = ("read", "submit")
MIN_KEY_LENGTH = 24
MAX_TX_BODY_BYTES = 8192     # a signed tx is far smaller than this
MAX_TXS_PER_REPLY = 1000

IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class ApiClientError(ValueError):
    """api_clients.toml has a mistake."""


class ApiRefused(Exception):
    """Stop this request with an HTTP error code and a plain-English reason."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class ApiClient:
    """One service allowed to use the Node API."""

    name: str
    key: str
    scopes: tuple[str, ...]
    ips: tuple[IpNetwork, ...]   # empty = any IP (ufw still limits who can connect)


# ---------- Loading api_clients.toml ----------

def load_api_clients(path: Path) -> list[ApiClient] | None:
    """Read the client list. None if the file does not exist (API stays off)."""
    if not path.exists():
        return None
    with open(path, "rb") as f:
        data = tomllib.load(f)
    clients = []
    keys_seen = set()
    for name, item in data.get("clients", {}).items():
        client = _read_client(name, item)
        if client.key in keys_seen:
            raise ApiClientError(f"client {name}: two clients share one key")
        keys_seen.add(client.key)
        clients.append(client)
    return clients


def _read_client(name: str, item: Any) -> ApiClient:
    """Check one [clients.NAME] table."""
    if not isinstance(item, dict):
        raise ApiClientError(f"client {name}: must be a table")
    key = item.get("key")
    if not isinstance(key, str) or len(key) < MIN_KEY_LENGTH:
        raise ApiClientError(f"client {name}: key must be at least {MIN_KEY_LENGTH} characters")
    scopes = item.get("scopes", [])
    if not isinstance(scopes, list) or len(scopes) == 0:
        raise ApiClientError(f"client {name}: scopes must be a list like [\"read\"]")
    for scope in scopes:
        if scope not in SCOPES:
            raise ApiClientError(f"client {name}: unknown scope {scope!r}")
    networks = []
    for text in item.get("ips", []):
        try:
            networks.append(ipaddress.ip_network(str(text), strict=False))
        except ValueError:
            raise ApiClientError(f"client {name}: {text!r} is not an IP address") from None
    return ApiClient(name, key, tuple(scopes), tuple(networks))


# ---------- Checking each request ----------

def find_client(clients: list[ApiClient], presented_key: str) -> ApiClient | None:
    """Find the client with this key.

    compare_digest takes the same time whether the first letter or the
    last letter is wrong, so an attacker can't guess the key letter by letter.
    """
    found = None
    for client in clients:
        if hmac.compare_digest(client.key.encode(), presented_key.encode()):
            found = client
    return found


def ip_allowed(client: ApiClient, host: str) -> bool:
    """True if the client may connect from this IP."""
    if len(client.ips) == 0:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    for network in client.ips:
        if address in network:
            return True
    return False


def require(request: Request, scope: str) -> ApiClient:
    """Check the Bearer key, the IP and the scope. Raise ApiRefused if any fail."""
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise ApiRefused(401, "send your key as: Authorization: Bearer <key>")
    client = find_client(request.app.state.clients, header[len("Bearer "):].strip())
    if client is None:
        raise ApiRefused(401, "unknown API key")
    host = request.client.host if request.client else ""
    if not ip_allowed(client, host):
        raise ApiRefused(403, f"this key may not be used from {host}")
    if scope not in client.scopes:
        raise ApiRefused(403, f"this key does not have the {scope} scope")
    return client


def node_of(request: Request) -> Node:
    return request.app.state.node


def reply(request: Request, data: dict[str, Any], status: int = 200) -> JSONResponse:
    """Every answer carries chain_id, so clients notice a reset."""
    data["chain_id"] = node_of(request).chain.chain_id
    return JSONResponse(data, status_code=status)


async def read_small_body(request: Request, limit: int) -> bytes:
    """Read the request body, but stop early if it is too big."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise ApiRefused(413, f"body is bigger than {limit} bytes")
    return body


# ---------- The app ----------

def make_node_api_app(node: Node, clients: list[ApiClient]) -> FastAPI:
    """Build the Node API for one node."""
    app = FastAPI(title=f"{node.coin_name} Node API", docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.node = node
    app.state.clients = clients

    @app.exception_handler(ApiRefused)
    async def refused(request: Request, err: ApiRefused) -> Response:
        return reply(request, {"error": err.message}, err.status)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, err: HTTPException) -> Response:
        return reply(request, {"error": str(err.detail)}, err.status_code)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request: Request, err: RequestValidationError) -> Response:
        return reply(request, {"error": "bad request parameters"}, 422)

    add_routes(app)
    return app


def add_routes(app: FastAPI) -> None:
    """All /v1 routes. Each one checks the key first."""

    @app.get("/v1/info")
    async def info(request: Request) -> Response:
        require(request, "read")
        node = node_of(request)
        stats = explorer.chain_stats(node.chain)
        return reply(request, {
            "coin_name": node.coin_name,
            "resource": node.skin.resource,   # what this chain counts (Water, Corn...)
            "symbol": node.skin.symbol,       # ticker for exchanges, like H2O
            "unit": node.skin.unit,           # like "gallons"
            # Suggested starting price at the bank: RB cents per 1 unit. A hint only.
            "rb_reference_cents": node.skin.rb_reference_cents,
            "height": stats["height"],
            "tip_hash": stats["tip_hash"],
            "difficulty": stats["difficulty"],
            "params_version": stats["params_version"],
            "target_block_seconds": stats["target_block_seconds"],
            "min_fee": node.chain.params.get("min_fee"),
        })

    @app.get("/v1/block/{height_or_hash}")
    async def block(request: Request, height_or_hash: str) -> Response:
        require(request, "read")
        node = node_of(request)
        entry = explorer.find_block(node.chain, height_or_hash)
        if entry is None:
            raise ApiRefused(404, "block not found")
        return reply(request, explorer.block_detail(node.chain, entry))

    @app.get("/v1/tx/{txid}")
    async def get_tx(request: Request, txid: str) -> Response:
        require(request, "read")
        found = node_of(request).tx_info(txid)
        if found is None:
            raise ApiRefused(404, "transaction not found")
        return reply(request, found)

    @app.get("/v1/address/{address}")
    async def address(request: Request, address: str) -> Response:
        require(request, "read")
        found = node_of(request).address_info(address, limit=0)
        if found is None:
            raise ApiRefused(404, "not a valid address")
        del found["txs"]
        del found["truncated"]
        return reply(request, found)

    @app.get("/v1/address/{address}/txs")
    async def address_txs(request: Request, address: str,
                          since_height: int = Query(0, ge=0),
                          limit: int = Query(500, ge=1, le=MAX_TXS_PER_REPLY)) -> Response:
        require(request, "read")
        found = node_of(request).address_info(address, since_height, limit)
        if found is None:
            raise ApiRefused(404, "not a valid address")
        return reply(request, {"address": found["address"], "since_height": since_height,
                               "txs": found["txs"], "truncated": found["truncated"]})

    @app.get("/v1/mempool")
    async def mempool(request: Request) -> Response:
        require(request, "read")
        return reply(request, {"txs": node_of(request).mempool_view()})

    @app.post("/v1/tx")
    async def submit(request: Request) -> Response:
        client = require(request, "submit")
        body = await read_small_body(request, MAX_TX_BODY_BYTES)
        try:
            data = json.loads(body)
        except ValueError:
            raise ApiRefused(400, "body must be one signed tx as JSON") from None
        try:
            txid = node_of(request).submit_tx(data)
        except SubmitError as err:
            raise ApiRefused(400, f"tx refused: {err}") from None
        log.info("Node API client %s submitted tx %s...", client.name, txid[:12])
        return reply(request, {"txid": txid, "status": "pending"})
