"""The Node API (8332): keys, scopes, IP limits, chain_id everywhere, submitting txs."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db as dbmod
import nodeapi
import tx as txmod
from helpers import Player, mine, new_chain
from node import Node
from nodeapi import ApiClient, ApiClientError
from tx import COIN, Transaction

FEE = COIN // 100
READ = "read-key-0123456789abcdefghij"
SUBMIT = "submit-key-0123456789abcdefghij"
FAR_AWAY = "far-away-key-0123456789abcdefgh"


@pytest.fixture
def node(tmp_path: Path) -> Node:
    return Node(new_chain(Player()), dbmod.Database(tmp_path / "chain.db"))


@pytest.fixture
def api(node: Node) -> TestClient:
    import ipaddress
    clients = [
        ApiClient("reader", READ, ("read",), ()),
        ApiClient("bank", SUBMIT, ("read", "submit"), ()),
        # TestClient connects from "testclient", which is not in 10.0.0.0/8.
        ApiClient("faraway", FAR_AWAY, ("read",), (ipaddress.ip_network("10.0.0.0/8"),)),
    ]
    return TestClient(nodeapi.make_node_api_app(node, clients))


def auth(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def rich(node: Node) -> Player:
    p = Player()
    mine(node.chain, p.address)
    return p


# ---------- Who may do what ----------

def test_no_key(api: TestClient, node: Node) -> None:
    r = api.get("/v1/info")
    assert r.status_code == 401
    assert r.json()["chain_id"] == node.chain.chain_id   # even errors carry chain_id


def test_wrong_key(api: TestClient) -> None:
    assert api.get("/v1/info", headers=auth("x" * 30)).status_code == 401


def test_read_key_cannot_submit(api: TestClient) -> None:
    r = api.post("/v1/tx", headers=auth(READ), json={})
    assert r.status_code == 403 and "submit" in r.json()["error"]


def test_ip_limit(api: TestClient) -> None:
    r = api.get("/v1/info", headers=auth(FAR_AWAY))
    assert r.status_code == 403


def test_unknown_route_and_bad_query_still_carry_chain_id(api: TestClient, node: Node) -> None:
    r = api.get("/v1/nope", headers=auth(READ))
    assert r.status_code == 404 and r.json()["chain_id"] == node.chain.chain_id
    r = api.get(f"/v1/address/{Player().address}/txs", headers=auth(READ),
                params={"since_height": "abc"})
    assert r.status_code == 422 and r.json()["chain_id"] == node.chain.chain_id


# ---------- Reading ----------

def test_info(api: TestClient, node: Node) -> None:
    rich(node)
    data = api.get("/v1/info", headers=auth(READ)).json()
    assert data["height"] == 1
    assert data["tip_hash"] == node.chain.tip.hash
    assert data["chain_id"] == node.chain.chain_id
    assert data["params_version"] == 0
    assert data["difficulty"] >= 1


def test_block_by_height_and_hash(api: TestClient, node: Node) -> None:
    rich(node)
    by_height = api.get("/v1/block/1", headers=auth(READ)).json()
    by_hash = api.get(f"/v1/block/{node.chain.tip.hash}", headers=auth(READ)).json()
    assert by_height["hash"] == by_hash["hash"] == node.chain.tip.hash
    assert api.get("/v1/block/5", headers=auth(READ)).status_code == 404


def test_address_and_history(api: TestClient, node: Node) -> None:
    alice, bob = rich(node), Player()
    for nonce in range(3):
        t = txmod.make_transfer(alice.key, bob.address, COIN, FEE, nonce, node.chain.chain_id)
        node.submit_tx(t.to_dict())
        mine(node.chain, Player().address, node.mempool.txs())
    data = api.get(f"/v1/address/{bob.address}", headers=auth(READ)).json()
    assert data["balance"] == 3 * COIN and data["nonce"] == 0
    assert "txs" not in data
    txs = api.get(f"/v1/address/{bob.address}/txs", headers=auth(READ),
                  params={"since_height": 3}).json()
    assert [row["height"] for row in txs["txs"]] == [3, 4]
    newest = txs["txs"][-1]
    assert newest["block_hash"] == node.chain.best[4] and newest["confirmations"] == 1
    limited = api.get(f"/v1/address/{bob.address}/txs", headers=auth(READ),
                      params={"limit": 1}).json()
    assert len(limited["txs"]) == 1 and limited["truncated"] is True


# ---------- Submitting ----------

def signed_transfer(node: Node, sender: Player, nonce: int = 0) -> Transaction:
    return txmod.make_transfer(sender.key, Player().address, 5 * COIN, FEE, nonce,
                               node.chain.chain_id)


def test_submit_then_pending_then_confirmed(api: TestClient, node: Node) -> None:
    alice = rich(node)
    t = signed_transfer(node, alice)
    r = api.post("/v1/tx", headers=auth(SUBMIT), json=t.to_dict())
    assert r.status_code == 200 and r.json()["txid"] == t.txid()

    pool = api.get("/v1/mempool", headers=auth(READ)).json()
    assert [row["txid"] for row in pool["txs"]] == [t.txid()]
    pending = api.get(f"/v1/tx/{t.txid()}", headers=auth(READ)).json()
    assert pending["status"] == "pending" and pending["confirmations"] == 0
    assert api.get(f"/v1/address/{alice.address}",
                   headers=auth(READ)).json()["pending_nonce"] == 1

    mine(node.chain, Player().address, node.mempool.txs())
    done = api.get(f"/v1/tx/{t.txid()}", headers=auth(READ)).json()
    assert done["status"] == "confirmed" and done["confirmations"] == 1 and done["height"] == 2


def test_submit_refuses_message_signature(api: TestClient, node: Node) -> None:
    """A signed message can never be submitted as a transaction."""
    alice = rich(node)
    t = Transaction(txmod.TRANSFER, alice.pubkey, Player().address, 5 * COIN, FEE, 0, "")
    sig = txmod.sign_message(alice.key, t.canonical_bytes().decode(), node.chain.chain_id)
    r = api.post("/v1/tx", headers=auth(SUBMIT), json=t.with_signature(sig).to_dict())
    assert r.status_code == 400 and "signature" in r.json()["error"]
    assert len(node.mempool) == 0


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"type": "transfer"}',
                                  b'{"amount": NaN}'])
def test_submit_bad_bodies(api: TestClient, body: bytes) -> None:
    r = api.post("/v1/tx", headers={**auth(SUBMIT), "Content-Type": "application/json"},
                 content=body)
    assert r.status_code == 400


def test_submit_body_too_big(api: TestClient) -> None:
    r = api.post("/v1/tx", headers=auth(SUBMIT), content=b"x" * 20_000)
    assert r.status_code == 413


def test_node_never_needs_a_private_key(api: TestClient, node: Node) -> None:
    """There is no route that takes a private key. Clients sign their own txs."""
    paths = [route.path for route in api.app.routes]
    for path in paths:
        assert "key" not in path and "sign" not in path


# ---------- api_clients.toml ----------

def test_load_clients(tmp_path: Path) -> None:
    path = tmp_path / "api_clients.toml"
    assert nodeapi.load_api_clients(path) is None      # no file = API off
    path.write_text('[clients.bank]\nkey = "' + "k" * 30 + '"\nscopes = ["read"]\n'
                    'ips = ["10.20.1.50", "10.30.0.0/16"]\n')
    clients = nodeapi.load_api_clients(path)
    assert clients[0].name == "bank" and len(clients[0].ips) == 2
    assert nodeapi.ip_allowed(clients[0], "10.30.4.4")
    assert not nodeapi.ip_allowed(clients[0], "10.20.1.51")


@pytest.mark.parametrize("text", [
    '[clients.a]\nkey = "short"\nscopes = ["read"]\n',
    '[clients.a]\nkey = "' + "k" * 30 + '"\nscopes = ["admin"]\n',
    '[clients.a]\nkey = "' + "k" * 30 + '"\nscopes = []\n',
    '[clients.a]\nkey = "' + "k" * 30 + '"\nscopes = ["read"]\nips = ["nope"]\n',
    '[clients.a]\nkey = "' + "k" * 30 + '"\nscopes = ["read"]\n'
    '[clients.b]\nkey = "' + "k" * 30 + '"\nscopes = ["read"]\n',
])
def test_bad_client_files(tmp_path: Path, text: str) -> None:
    path = tmp_path / "api_clients.toml"
    path.write_text(text)
    with pytest.raises(ApiClientError):
        nodeapi.load_api_clients(path)


def test_example_file_is_valid_and_fake() -> None:
    example = Path(__file__).resolve().parent.parent / "server" / "api_clients.example.toml"
    clients = nodeapi.load_api_clients(example)
    assert clients and all("FAKE" in c.key for c in clients)
