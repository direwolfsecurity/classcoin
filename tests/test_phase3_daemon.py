"""Phase 3 end to end, against a real classcoind:
Node API submit -> mempool -> stratum job -> mined block -> web + SSE see it.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import httpx
import pytest

import tx as txmod
from daemon_helpers import READ_KEY, RIG_KEY, SUBMIT_KEY, Daemon, wait_for
from fake_miner import FakeMiner
from helpers import Player
from tx import COIN


@pytest.fixture(scope="module")
def daemon(tmp_path_factory: pytest.TempPathFactory):
    d = Daemon(tmp_path_factory.mktemp("phase3"))
    d.start()
    yield d
    d.stop()


def api(d: Daemon, key: str) -> httpx.Client:
    return httpx.Client(base_url=f"http://127.0.0.1:{d.api_port}",
                        headers={"Authorization": f"Bearer {key}"}, timeout=10)


def mine_one(miner: FakeMiner, last_job=None):
    """Wait for a job, mine it, and return the job."""
    job = miner.wait_job(newer_than=last_job)
    assert miner.submit(job, miner.solve(job))["result"] is True
    return job


def bank_key(d: Daemon):
    """CENTRAL_BANK's key. With no flag holders, rig rewards end up there (the house wins)."""
    keys = json.loads((d.data_dir / "server_keys.json").read_text())
    return txmod.private_key_from_hex(keys["CENTRAL_BANK"])


class SseListener(threading.Thread):
    """Reads /events in the background and keeps the event names."""

    def __init__(self, url: str) -> None:
        super().__init__(daemon=True)
        self.url = url
        self.events: list[str] = []
        self.blocks: list[dict] = []

    def run(self) -> None:
        try:
            self.read_events()
        except httpx.HTTPError:
            pass   # the daemon stopped at the end of the tests

    def read_events(self) -> None:
        with httpx.stream("GET", self.url, timeout=30) as response:
            name = ""
            for line in response.iter_lines():
                if line.startswith("event: "):
                    name = line[len("event: "):]
                    self.events.append(name)
                elif line.startswith("data: ") and name == "block":
                    self.blocks.append(json.loads(line[len("data: "):]))


def test_tx_from_node_api_gets_mined_and_shows_everywhere(daemon: Daemon) -> None:
    web_base = f"http://127.0.0.1:{daemon.web_port}"
    listener = SseListener(web_base + "/events")
    listener.start()
    wait_for(lambda: "hello" in listener.events, 10, "SSE hello")

    miner = FakeMiner("127.0.0.1", daemon.port)
    assert miner.login("pi01.e2e", RIG_KEY)["result"] is True
    job = mine_one(miner)                     # reward -> MINE_ESCROW -> swept to CENTRAL_BANK
    wait_for(lambda: listener.blocks, 10, "SSE block event")
    job = mine_one(miner, job)                # this block confirms the sweep
    assert listener.blocks[-1]["found_by"] == "pi01"

    reader = api(daemon, READ_KEY)
    info = reader.get("/v1/info").json()
    chain_id = info["chain_id"]
    assert info["height"] >= 1

    # The server pays a player (a system address pays no fee). Signed here, not by the node.
    player = Player()
    key = bank_key(daemon)
    bank = txmod.address_from_pubkey(txmod.pubkey_hex(key))
    wait_for(lambda: reader.get(f"/v1/address/{bank}").json()["balance"] > 0, 10, "bank coins")
    nonce = reader.get(f"/v1/address/{bank}").json()["pending_nonce"]
    t = txmod.make_transfer(key, player.address, 5 * COIN, 0, nonce, chain_id, "e2e payout")
    r = api(daemon, SUBMIT_KEY).post("/v1/tx", json=t.to_dict())
    assert r.status_code == 200, r.text
    assert r.json()["chain_id"] == chain_id

    # The next block's job carries the tx. Mine until it is confirmed.
    for _ in range(3):
        job = mine_one(miner, job)
        found = reader.get(f"/v1/tx/{t.txid()}").json()
        if found.get("status") == "confirmed":
            break
    wait_for(lambda: reader.get(f"/v1/tx/{t.txid()}").json()["status"] == "confirmed",
             10, "tx confirmed")
    assert reader.get(f"/v1/address/{player.address}").json()["balance"] == 5 * COIN

    page = httpx.get(f"{web_base}/address/{player.address}").text
    assert "e2e payout" in page
    dash = httpx.get(f"{web_base}/api/dashboard").json()
    rigs = {r["rig_id"]: r for r in dash["rigs"]}
    assert rigs["pi01"]["online"] is True and rigs["pi01"]["blocks_recent"] >= 2
    miner.close()


def test_message_signature_refused_by_real_node(daemon: Daemon) -> None:
    chain_id = api(daemon, READ_KEY).get("/v1/info").json()["chain_id"]
    key = bank_key(daemon)
    pub = txmod.pubkey_hex(key)
    t = txmod.Transaction(txmod.TRANSFER, pub, Player().address, COIN, 0, 0, "")
    sig = txmod.sign_message(key, t.canonical_bytes().decode(), chain_id)
    r = api(daemon, SUBMIT_KEY).post("/v1/tx", json=t.with_signature(sig).to_dict())
    assert r.status_code == 400 and "signature" in r.json()["error"]


def test_web_serves_pi_files(daemon: Daemon) -> None:
    root = Path(__file__).resolve().parent.parent
    r = httpx.get(f"http://127.0.0.1:{daemon.web_port}/miner.py")
    assert r.status_code == 200 and r.content == (root / "miner" / "miner.py").read_bytes()


def test_node_api_off_without_clients_file(tmp_path: Path) -> None:
    d = Daemon(tmp_path)
    d.api_clients.unlink()
    d.start()
    try:
        assert "Node API is off" in d.log()
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://127.0.0.1:{d.api_port}/v1/info", timeout=2)
        assert httpx.get(f"http://127.0.0.1:{d.web_port}/").status_code == 200
    finally:
        d.stop()
