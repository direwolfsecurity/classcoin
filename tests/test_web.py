"""The web site (8080): pages, JSON, Pi files, safety headers, live events."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db as dbmod
import tx as txmod
import web
from helpers import Player, mine, new_chain
from node import Node
from tx import COIN

FEE = COIN // 100


@pytest.fixture
def node(tmp_path) -> Node:
    c = new_chain(Player())
    return Node(c, dbmod.Database(tmp_path / "chain.db"))


@pytest.fixture
def client(node: Node) -> TestClient:
    return TestClient(web.make_web_app(node))


def rich(node: Node) -> Player:
    p = Player()
    mine(node.chain, p.address)
    return p


@pytest.mark.parametrize("path", ["/", "/blocks", "/block/0", "/mempool",
                                  "/static/style.css", "/static/dashboard.js"])
def test_pages_load(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200


def test_every_page_has_safety_headers(client: TestClient) -> None:
    r = client.get("/")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "default-src 'self'" in csp
    assert r.headers["x-content-type-options"] == "nosniff"


def test_no_cdn_and_no_inline_script(client: TestClient) -> None:
    html = client.get("/").text
    assert "http://" not in html and "https://" not in html
    assert "<script>" not in html          # only <script src="/static/...">


def test_no_docs_page(client: TestClient) -> None:
    # FastAPI's /docs loads files from a CDN. We are air-gapped.
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_not_found_pages(client: TestClient) -> None:
    assert client.get("/block/999").status_code == 404
    assert client.get("/tx/" + "0" * 64).status_code == 404
    assert client.get("/address/nope").status_code == 404


def test_block_tx_and_address_pages(client: TestClient, node: Node) -> None:
    alice, bob = rich(node), Player()
    t = txmod.make_transfer(alice.key, bob.address, 5 * COIN, FEE, 0, node.chain.chain_id, "lunch")
    node.submit_tx(t.to_dict())
    assert "Waiting in the mempool" in client.get(f"/tx/{t.txid()}").text
    mine(node.chain, Player().address, node.mempool.txs())
    page = client.get("/block/2").text
    assert t.txid()[:12] in page
    assert "lunch" in client.get(f"/tx/{t.txid()}").text
    address_page = client.get(f"/address/{bob.address}").text
    assert "5 coins" in address_page


def test_memo_is_escaped(client: TestClient, node: Node) -> None:
    """A memo is student-written text. It must never run as HTML."""
    alice = rich(node)
    memo = "<script>alert(1)</script>"
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 0, node.chain.chain_id, memo)
    node.submit_tx(t.to_dict())
    html = client.get(f"/tx/{t.txid()}").text
    assert memo not in html
    assert "&lt;script&gt;" in html


def test_search_redirects(client: TestClient, node: Node) -> None:
    alice = rich(node)
    r = client.get("/search", params={"q": "1"}, follow_redirects=False)
    assert r.headers["location"] == "/block/1"
    r = client.get("/search", params={"q": node.chain.tip.hash}, follow_redirects=False)
    assert r.headers["location"] == f"/block/{node.chain.tip.hash}"
    r = client.get("/search", params={"q": alice.address}, follow_redirects=False)
    assert r.headers["location"] == f"/address/{alice.address}"
    assert client.get("/search", params={"q": "nonsense"}).status_code == 404


def test_json_api(client: TestClient, node: Node) -> None:
    rich(node)
    dash = client.get("/api/dashboard").json()
    assert dash["stats"]["height"] == 1
    assert dash["blocks"][0]["height"] == 1
    assert client.get("/api/blocks", params={"limit": 1}).json()[0]["height"] == 1
    assert client.get("/api/block/1").json()["confirmations"] == 1
    assert client.get("/api/block/77").status_code == 404
    assert client.get("/api/mempool").json() == []


def test_pi_files_are_served(client: TestClient) -> None:
    for name in web.PI_FILES:
        r = client.get(f"/{name}")
        assert r.status_code == 200
        assert r.content == web.PI_FILES[name].read_bytes()


# ---------- Live events ----------

def test_sse_message_format() -> None:
    text = web.sse_message("block", {"height": 3})
    assert text == 'event: block\ndata: {"height":3}\n\n'


def test_event_stream_sends_hello_then_events(node: Node) -> None:
    async def run() -> list[str]:
        queue = node.feed.subscribe()
        stream = web.event_stream(node, queue)
        got = [await stream.__anext__(), await stream.__anext__()]
        node.feed.publish("block", {"height": 9})
        got.append(await stream.__anext__())
        await stream.aclose()
        assert len(node.feed.queues) == 0     # closing the stream unsubscribes
        return got

    retry, hello, block = asyncio.run(run())
    assert retry.startswith("retry:")
    assert json.loads(hello.split("data: ")[1])["chain_id"] == node.chain.chain_id
    assert block.startswith("event: block\n")


def test_live_viewer_limit(node: Node, monkeypatch) -> None:
    import node as node_module
    monkeypatch.setattr(node_module, "MAX_LIVE_CLIENTS", 1)
    assert node.feed.subscribe() is not None
    assert node.feed.subscribe() is None


def test_slow_viewer_never_blocks(node: Node) -> None:
    async def run() -> None:
        queue = node.feed.subscribe()
        for i in range(500):      # far more than the queue holds
            node.feed.publish("tx", {"n": i})
        assert queue.full()

    asyncio.run(run())


def test_close_all_ends_streams_politely(node: Node) -> None:
    async def run() -> list[str]:
        queue = node.feed.subscribe()
        stream = web.event_stream(node, queue)
        got = [await stream.__anext__(), await stream.__anext__()]
        node.feed.close_all()
        with pytest.raises(StopAsyncIteration):
            await stream.__anext__()
        assert len(node.feed.queues) == 0
        return got

    asyncio.run(run())


@pytest.mark.parametrize("page,scripts", [("player.html", ["player.js"]), ("wallet.html", ["wallet.js"])])
def test_scripts_only_use_ids_on_their_page(page: str, scripts: list[str]) -> None:
    """A renamed button would break the wallet without any error on the server."""
    server = Path(__file__).resolve().parent.parent / "server"
    html = (server / "templates" / page).read_text()
    assert "wallet-store.js" in html
    for name in scripts:
        code = (server / "static" / name).read_text()
        for used in set(re.findall(r'(?:\$|show)\("([a-z0-9-]+)"', code)):
            assert f'id="{used}"' in html, (name, used)
