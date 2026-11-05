"""Phase 4: the CLI wallet, the browser wallet's server side, and sending coins."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db as dbmod
import mempool as mempool_module
import tx as txmod
import web
from helpers import Player, mine, new_chain
from node import Node
from tx import COIN

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "wallet"))
import wallet as walletmod  # noqa: E402

CHAIN_ID = "00112233aabbccdd"
FEE = COIN // 100


# ---------- wallet.py makes exactly the same bytes as tx.py ----------

@pytest.mark.parametrize("memo", ["", "lunch", "Привет ☃ 😀 \"q\" \\ x"])
def test_wallet_transfer_matches_server(memo: str) -> None:
    p, to = Player(), Player()
    mine_tx = walletmod.make_transfer(p.key, to.address, 5 * COIN, FEE, 7, CHAIN_ID, memo)
    server_tx = txmod.make_transfer(p.key, to.address, 5 * COIN, FEE, 7, CHAIN_ID, memo)
    assert mine_tx == server_tx.to_dict()           # Ed25519 is deterministic
    assert walletmod.txid_of(mine_tx) == server_tx.txid()
    assert txmod.signature_ok(txmod.tx_from_dict(mine_tx), CHAIN_ID)


def test_wallet_message_matches_server() -> None:
    p = Player()
    text = "rosenbank-link:1234567890:abc\nline 2"
    sig = walletmod.sign_message(p.key, text, CHAIN_ID)
    assert sig == txmod.sign_message(p.key, text, CHAIN_ID)
    assert txmod.verify_message(p.pubkey, text, sig, CHAIN_ID)
    assert walletmod.verify_message(p.pubkey, text, sig, CHAIN_ID)
    assert not walletmod.verify_message(p.pubkey, text + "!", sig, CHAIN_ID)


@pytest.mark.parametrize("text", ["0", "1.5", "0.00000001", "21000000", ".5"])
def test_wallet_coins_match_server(text: str) -> None:
    assert walletmod.parse_coins(text) == txmod.parse_coins(text)
    units = walletmod.parse_coins(text)
    assert walletmod.format_coins(units) == txmod.format_coins(units)


def test_wallet_address_matches_server() -> None:
    p = Player()
    assert walletmod.address_from_pubkey(walletmod.pubkey_hex(p.key)) == p.address


def test_wallet_runs_on_python_39() -> None:
    """Students may have older Pythons. No 3.10+ syntax allowed."""
    source = (ROOT / "wallet" / "wallet.py").read_text()
    ast.parse(source, feature_version=(3, 9))
    assert "from __future__ import annotations" in source


# ---------- The wallet file ----------

def test_plain_wallet_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "w" / "wallet.json"
    key_hex = walletmod.private_hex(Player().key)
    walletmod.save_wallet(path, key_hex, "http://x", None)
    assert path.stat().st_mode & 0o077 == 0
    data = walletmod.read_wallet(path)
    assert walletmod.private_hex(walletmod.load_key(data)) == key_hex
    with pytest.raises(walletmod.WalletError, match="already exists"):
        walletmod.save_wallet(path, key_hex, "http://x", None)


def test_encrypted_wallet(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "wallet.json"
    key_hex = walletmod.private_hex(Player().key)
    walletmod.save_wallet(path, key_hex, "http://x", "correct horse")
    text = path.read_text()
    assert key_hex not in text and "encrypted_key" in text
    data = walletmod.read_wallet(path)
    monkeypatch.setenv("CLASSCOIN_WALLET_PASSWORD", "correct horse")
    assert walletmod.private_hex(walletmod.load_key(data)) == key_hex
    monkeypatch.setenv("CLASSCOIN_WALLET_PASSWORD", "wrong")
    with pytest.raises(walletmod.WalletError, match="wrong password"):
        walletmod.load_key(data)


def test_warns_about_readable_wallet(tmp_path: Path, capsys) -> None:
    path = tmp_path / "wallet.json"
    walletmod.save_wallet(path, walletmod.private_hex(Player().key), "http://x", None)
    path.chmod(0o644)
    walletmod.read_wallet(path)
    assert "can be read by other users" in capsys.readouterr().out


# ---------- Web: public submit, info, wallet pages ----------

@pytest.fixture
def node(tmp_path: Path) -> Node:
    return Node(new_chain(Player()), dbmod.Database(tmp_path / "chain.db"))


@pytest.fixture
def client(node: Node) -> TestClient:
    return TestClient(web.make_web_app(node))


def rich(node: Node) -> Player:
    p = Player()
    mine(node.chain, p.address)
    return p


def test_api_info(client: TestClient, node: Node) -> None:
    data = client.get("/api/info").json()
    assert data["chain_id"] == node.chain.chain_id
    assert data["min_fee"] == node.chain.params.get("min_fee")
    assert data["memo_max"] == 64 and data["https_port"] is None


def test_public_submit(client: TestClient, node: Node) -> None:
    alice = rich(node)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 0, node.chain.chain_id)
    r = client.post("/api/tx", json=t.to_dict())
    assert r.status_code == 200 and r.json()["txid"] == t.txid()
    again = client.post("/api/tx", json=t.to_dict())
    assert again.status_code == 400 and "already" in again.json()["error"]


@pytest.mark.parametrize("body, code", [(b"nope", 400), (b"{}", 400), (b"x" * 9000, 413)])
def test_public_submit_bad_bodies(client: TestClient, body: bytes, code: int) -> None:
    assert client.post("/api/tx", content=body).status_code == code


def test_public_submit_refuses_message_signature(client: TestClient, node: Node) -> None:
    alice = rich(node)
    t = txmod.Transaction(txmod.TRANSFER, alice.pubkey, Player().address, COIN, FEE, 0, "")
    sig = txmod.sign_message(alice.key, t.canonical_bytes().decode(), node.chain.chain_id)
    r = client.post("/api/tx", json=t.with_signature(sig).to_dict())
    assert r.status_code == 400 and "signature" in r.json()["error"]


def test_submit_rate_limit(client: TestClient) -> None:
    client.app.state.submit_limiter = web.RateLimiter(2, 60)
    codes = [client.post("/api/tx", content=b"{}").status_code for _ in range(3)]
    assert codes == [400, 400, 429]


def test_rate_limiter_window() -> None:
    limiter = web.RateLimiter(2, 60)
    assert limiter.allow("a", 0) and limiter.allow("a", 1)
    assert not limiter.allow("a", 2)
    assert limiter.allow("b", 2)            # other people are not blocked
    assert limiter.allow("a", 61.5)         # the window moved on


@pytest.mark.parametrize("path", ["/wallet", "/wallet/selftest", "/static/wallet.js",
                                  "/static/wallet-core.js", "/static/selftest.js"])
def test_wallet_pages_load(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 200


def test_wallet_page_has_no_inline_script(client: TestClient) -> None:
    html = client.get("/wallet").text
    assert "<script>" not in html and "/static/wallet-core.js" in html


def test_wallet_py_download(client: TestClient) -> None:
    r = client.get("/wallet.py")
    assert r.content == (ROOT / "wallet" / "wallet.py").read_bytes()


def test_ca_cert_download(node: Node, tmp_path: Path) -> None:
    ca = tmp_path / "ca.crt"
    client = TestClient(web.make_web_app(node, 8443, ca))
    assert client.get("/ca.crt").status_code == 404     # no CA made yet
    ca.write_text("-----BEGIN CERTIFICATE-----\n")
    assert client.get("/ca.crt").status_code == 200
    assert client.get("/api/info").json()["https_port"] == 8443


def test_selftest_vectors_are_right(client: TestClient) -> None:
    """The browser compares itself with these. Make sure the SERVER's answers are right."""
    v = client.get("/api/wallet-selftest").json()
    key = txmod.private_key_from_hex(v["seed"])
    assert txmod.pubkey_hex(key) == v["pubkey"]
    assert txmod.address_from_pubkey(v["pubkey"]) == v["address"]
    assert len(v["txs"]) == 2
    for item in v["txs"]:
        t = txmod.tx_from_dict(item["tx"])
        assert str(t.amount) == item["amount_text"]
        assert t.canonical_bytes().decode() == item["canonical"]
        assert t.txid() == item["txid"]
        assert txmod.signature_ok(t, v["chain_id"])
    assert any(ord(ch) > 0xFFFF for ch in v["txs"][1]["tx"]["memo"])   # emoji = surrogate pair
    assert "\\u007f" in v["txs"][1]["canonical"]                       # DEL is escaped
    assert txmod.verify_message(v["pubkey"], v["message"], v["message_signature"], v["chain_id"])
    for text, units in v["coins"]:
        assert txmod.parse_coins(text) == units


def test_static_js_is_ascii() -> None:
    """Hidden non-ASCII characters in JS have bitten us before. Keep these files ASCII."""
    for name in ("wallet-core.js", "wallet.js", "selftest.js", "dashboard.js"):
        (ROOT / "server" / "static" / name).read_bytes().decode("ascii")


# ---------- Mempool fair use ----------

def test_per_sender_limit(node: Node, monkeypatch) -> None:
    monkeypatch.setattr(mempool_module, "MAX_PER_SENDER", 2)
    alice = rich(node)
    for nonce in range(2):
        t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, nonce, node.chain.chain_id)
        node.mempool.add(t)
    third = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 2, node.chain.chain_id)
    with pytest.raises(mempool_module.MempoolError, match="waiting"):
        node.mempool.add(third)


def test_old_txs_expire(node: Node, monkeypatch) -> None:
    alice = rich(node)
    t = txmod.make_transfer(alice.key, Player().address, COIN, FEE, 0, node.chain.chain_id)
    node.mempool.add(t)
    node.mempool.entries[0].added_at = int(time.time()) - mempool_module.EXPIRE_SECONDS - 5
    assert len(node.mempool) == 0
    node.mempool.add(t)       # the sender can send it again
    assert len(node.mempool) == 1


# ---------- The real CLI against a real daemon ----------

def run_wallet(*args: str) -> str:
    result = subprocess.run([sys.executable, str(ROOT / "wallet" / "wallet.py"), *args],
                            capture_output=True, text=True, timeout=60)
    return result.stdout + result.stderr


def test_cli_end_to_end(tmp_path: Path) -> None:
    from daemon_helpers import RIG_KEY, Daemon, wait_for
    from fake_miner import FakeMiner

    d = Daemon(tmp_path)
    d.start()
    try:
        server = f"http://127.0.0.1:{d.web_port}"
        miner = FakeMiner("127.0.0.1", d.port)
        miner.login("pi01.cli", RIG_KEY)
        job = miner.wait_job()
        miner.submit(job, miner.solve(job))          # 50 coins: escrow, then swept to the bank
        wait_for(lambda: d.height() >= 1, 10, "block 1")
        job = miner.wait_job(newer_than=job)
        miner.submit(job, miner.solve(job))          # confirms the sweep to CENTRAL_BANK
        wait_for(lambda: d.height() >= 2, 10, "block 2")

        keys = json.loads((d.data_dir / "server_keys.json").read_text())
        escrow_wallet = tmp_path / "bank.json"
        out = run_wallet("--wallet", str(escrow_wallet), "--server", server,
                         "import-key", keys["CENTRAL_BANK"])
        assert "Your address" in out
        player_wallet = tmp_path / "player.json"
        run_wallet("--wallet", str(player_wallet), "--server", server, "new")
        player = run_wallet("--wallet", str(player_wallet), "address").strip()
        assert txmod.is_address(player)

        out = run_wallet("--wallet", str(escrow_wallet), "send", player, "7.5",
                         "--fee", "0", "--memo", "cli payout", "--yes")
        assert "Sent! txid" in out, out
        txid = out.split("txid ")[1].split()[0]
        for _ in range(3):
            job = miner.wait_job(newer_than=job)
            miner.submit(job, miner.solve(job))
            if "confirmed" in run_wallet("--server", server, "tx", txid):
                break
        assert "confirmed" in run_wallet("--server", server, "tx", txid)
        assert "7.5 coins" in run_wallet("--wallet", str(player_wallet), "balance")
        assert "cli payout" in run_wallet("--wallet", str(player_wallet), "history")

        out = run_wallet("--wallet", str(player_wallet), "sign-message", "link 42")
        pub = out.split("Public key: ")[1].split()[0]
        sig = out.split("Signature:  ")[1].split()[0]
        info = json.loads(run_http(f"{server}/api/info"))
        assert txmod.verify_message(pub, "link 42", sig, info["chain_id"])
        assert "GOOD" in run_wallet("--server", server, "verify-message", pub, sig, "link 42")
        assert "BAD" in run_wallet("--server", server, "verify-message", pub, sig, "link 43")

        assert "not enough coins" in run_wallet("--wallet", str(player_wallet), "send",
                                                Player().address, "100", "--yes")
        miner.close()
    finally:
        d.stop()


def run_http(url: str) -> str:
    import urllib.request
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.read().decode()


def test_https_web_site_for_the_wallet(tmp_path: Path) -> None:
    import ssl

    import certs
    import httpx
    from daemon_helpers import Daemon

    tls = tmp_path / "tls"
    certs.make_ca(tls)
    certs.make_server_cert(tls, ["127.0.0.1"], [])
    d = Daemon(tmp_path)
    d.extra_args = ["--tls-dir", str(tls)]
    d.start()
    try:
        context = ssl.create_default_context(cafile=str(tls / certs.CA_CERT))
        r = httpx.get(f"https://127.0.0.1:{d.https_port}/wallet", verify=context)
        assert r.status_code == 200 and "wallet-core.js" in r.text
        info = httpx.get(f"http://127.0.0.1:{d.web_port}/api/info").json()
        assert info["https_port"] == d.https_port
        ca = httpx.get(f"http://127.0.0.1:{d.web_port}/ca.crt")
        assert ca.status_code == 200 and ca.content == (tls / certs.CA_CERT).read_bytes()
    finally:
        d.stop()


# ---------- Offline install: wheels hosted by the server ----------

def test_wheels_index_and_files(node: Node, tmp_path: Path) -> None:
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "cryptography-1.0-cp39-abi3-win_amd64.whl").write_bytes(b"wheel bytes")
    (wheels / "notes.txt").write_text("not a wheel")
    (tmp_path / "secret.whl").write_text("outside the folder")
    client = TestClient(web.make_web_app(node, wheels_dir=wheels))
    index = client.get("/wheels/").text
    assert 'href="/wheels/cryptography-1.0-cp39-abi3-win_amd64.whl"' in index
    assert "notes.txt" not in index
    r = client.get("/wheels/cryptography-1.0-cp39-abi3-win_amd64.whl")
    assert r.status_code == 200 and r.content == b"wheel bytes"
    assert client.get("/wheels/notes.txt").status_code == 404
    assert client.get("/wheels/..%2Fsecret.whl").status_code == 404


def test_wheels_index_empty_when_no_folder(client: TestClient) -> None:
    r = client.get("/wheels/")
    assert r.status_code == 200 and "href" not in r.text


def test_install_tries_server_then_internet(monkeypatch) -> None:
    calls = []

    def fake_call(command: list[str]) -> int:
        calls.append(command)
        return 1 if "--no-index" in command else 0   # the server has no wheels

    monkeypatch.setattr(walletmod, "HAVE_CRYPTO", False)
    monkeypatch.setattr(walletmod.subprocess, "call", fake_call)
    walletmod.cmd_install("http://miner.cyber-prey.com:8080")
    first, second = calls
    assert first[first.index("--find-links") + 1] == "http://miner.cyber-prey.com:8080/wheels/"
    assert first[first.index("--trusted-host") + 1] == "miner.cyber-prey.com"
    assert "--no-index" not in second and second[-1] == "cryptography"


def test_install_gives_up_politely(monkeypatch) -> None:
    monkeypatch.setattr(walletmod, "HAVE_CRYPTO", False)
    monkeypatch.setattr(walletmod.subprocess, "call", lambda command: 1)
    with pytest.raises(walletmod.WalletError, match="instructor"):
        walletmod.cmd_install("http://x:8080")


def test_no_permission_warning_on_windows(tmp_path: Path, capsys, monkeypatch) -> None:
    path = tmp_path / "wallet.json"
    walletmod.save_wallet(path, walletmod.private_hex(Player().key), "http://x", None)
    path.chmod(0o666)
    monkeypatch.setattr(walletmod.os, "name", "nt")
    walletmod.read_wallet(path)
    assert "can be read" not in capsys.readouterr().out
