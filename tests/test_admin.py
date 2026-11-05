"""Phase 5: admin actions, the admin site's locks, and coinctl."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import admin as adminmod
import adminweb
import db as dbmod
import stratum
import tx as txmod
import web
from admin import Admin, AdminError, Who
from helpers import SYSTEM, Player, mine, new_chain
from node import Node
from stratum import StratumServer
from tx import COIN

ROOT = Path(__file__).resolve().parent.parent
WHO = Who("test", "127.0.0.1")


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Admin, Node, Player]:
    admin_player = Player()
    c = new_chain(admin_player)
    database = dbmod.Database(tmp_path / "chain.db")
    dbmod.start_chain(database, c.block_at(0))
    node = Node(c, database)
    pool = StratumServer(c, database, {}, 1, 4096)
    node.pool = pool
    keys = {"admin": txmod.private_key_to_hex(admin_player.key)}
    for name, player in SYSTEM.items():
        keys[name] = txmod.private_key_to_hex(player.key)
    return Admin(node, keys, tmp_path, 1), node, admin_player


def mine_pool(node: Node) -> None:
    mine(node.chain, Player().address, node.mempool.txs())


# ---------- Live params ----------

def test_set_param_is_a_governance_tx(setup) -> None:
    admin, node, _ = setup
    queue = node.feed.subscribe()
    txid = admin.set_params({"block_reward": "75"}, WHO)
    assert node.mempool.get(txid).tx.type == txmod.GOVERNANCE
    assert node.chain.params.get("block_reward") == 50 * COIN      # not yet
    mine_pool(node)
    node.block_added(node.chain.tip.block, "tip")
    assert node.chain.params.get("block_reward") == 75 * COIN      # from the next block on
    events = [queue.get_nowait() for _ in range(queue.qsize())]
    texts = [data["text"] for name, data in events if name == "announce"]
    assert texts == ["RULE CHANGE: block_reward = 75 coins"]


@pytest.mark.parametrize("changes", [{"nope": "1"}, {"block_reward": "abc"},
                                     {"temp_resume_c": "79"}, {}])
def test_bad_param_changes_refused(setup, changes) -> None:
    admin, node, _ = setup
    with pytest.raises(AdminError):
        admin.set_params(changes, WHO)
    assert len(node.mempool) == 0


def test_params_view_has_descriptions_and_history(setup) -> None:
    admin, node, _ = setup
    admin.set_params({"min_fee": "0.02"}, WHO)
    mine_pool(node)
    row = [p for p in admin.params_view() if p["name"] == "min_fee"][0]
    assert row["value"] == "0.02 coins" and row["default"] == "0.01 coins"
    assert row["description"] and row["history"][0]["new"] == "0.02 coins"


def test_schedule_starts_and_changes_back(setup) -> None:
    admin, node, _ = setup
    now = int(time.time())
    admin.schedule({"block_reward": "100"}, now + 10, now + 20, "gold rush", WHO)
    admin.tick(now + 5)
    assert len(node.mempool) == 0                     # too early
    admin.tick(now + 10)
    mine_pool(node)
    assert node.chain.params.get("block_reward") == 100 * COIN
    assert admin.db.schedules()[0]["status"] == "active"
    admin.tick(now + 21)
    mine_pool(node)
    assert node.chain.params.get("block_reward") == 50 * COIN   # changed back by itself
    assert admin.db.schedules()[0]["status"] == "done"


def test_cancel_active_schedule_changes_back_now(setup) -> None:
    admin, node, _ = setup
    now = int(time.time())
    schedule_id = admin.schedule({"block_reward": "100"}, now, now + 3600, "", WHO)
    admin.tick(now)
    mine_pool(node)
    admin.cancel_schedule(schedule_id, WHO)
    mine_pool(node)
    assert node.chain.params.get("block_reward") == 50 * COIN


def test_pause_is_saved_and_comes_back(setup) -> None:
    admin, node, _ = setup
    admin.set_paused(True, WHO)
    assert node.pool.network_paused
    node.pool.network_paused = False          # like a restart
    admin.restore_pause_setting()
    assert node.pool.network_paused


# ---------- Rigs ----------

def test_rig_keys_are_hashed_and_shown_once(setup) -> None:
    admin, node, _ = setup
    key = admin.add_rig("pi03", "dedicated", "", WHO)
    rows = admin.db.all_rigs()
    assert rows[0]["key_hash"] == stratum.hash_rig_key(key)
    assert key not in json.dumps(rows) and key not in json.dumps(admin.rigs_view())
    assert "key_hash" not in admin.rigs_view()[0]
    assert node.pool.rigs["pi03"].key_hash == stratum.hash_rig_key(key)
    new_key = admin.rotate_rig_key("pi03", WHO)
    assert new_key != key and node.pool.rigs["pi03"].key_hash == stratum.hash_rig_key(new_key)


def test_rig_settings(setup) -> None:
    admin, node, _ = setup
    admin.add_rig("pi-train", "city", "DCC train control", WHO)
    admin.update_rig("pi-train", {"workers": "1", "paused": "true", "payout_pct": "250",
                                  "temp_pause_c": "70", "temp_resume_c": "60"}, WHO)
    rig = node.pool.rigs["pi-train"]
    assert rig.paused and rig.workers == 1 and rig.payout_pct == 250
    admin.update_rig("pi-train", {"workers": ""}, WHO)
    assert node.pool.rigs["pi-train"].workers is None          # back to the default
    for bad in ({"workers": "99"}, {"temp_resume_c": "75"}, {"nope": "1"}, {"paused": "maybe"}):
        with pytest.raises(AdminError):
            admin.update_rig("pi-train", bad, WHO)


@pytest.mark.parametrize("rig_id", ["", "-pi", "a" * 21, "pi 03", "pi_03"])
def test_bad_rig_ids(setup, rig_id: str) -> None:
    admin, _, _ = setup
    with pytest.raises(AdminError):
        admin.add_rig(rig_id, "dedicated", "", WHO)


def test_rigs_file_imported_only_into_empty_registry(setup, tmp_path: Path) -> None:
    admin, node, _ = setup
    rigs_file = tmp_path / "rigs.toml"
    rigs_file.write_text('[rigs.pi01]\nkey = "aaaaaaaaaaaaaaaaaaaa"\n')
    assert admin.import_rigs_file(rigs_file) == 1
    rigs_file.write_text('[rigs.pi09]\nkey = "bbbbbbbbbbbbbbbbbbbb"\n')
    assert admin.import_rigs_file(rigs_file) == 0              # registry not empty any more
    assert [row["rig_id"] for row in admin.db.all_rigs()] == ["pi01"]


def test_ban_and_unban(setup) -> None:
    admin, node, _ = setup
    admin.ban("10.9.9.9", "spam", WHO)
    assert node.pool.banned_ips == {"10.9.9.9": "spam"}
    admin.unban("10.9.9.9", WHO)
    assert node.pool.banned_ips == {}
    with pytest.raises(AdminError):
        admin.ban("not-an-ip", "", WHO)


# ---------- Players ----------

def test_roster_import(setup) -> None:
    admin, node, _ = setup
    alice = Player()
    text = ("﻿First,Last,Alias,Address\n"
            f"Alice,Koval,akoval,{alice.address}\nJohn,Smith,jsmith,\n")
    assert admin.import_roster(text, WHO) == {"added": 2, "updated": 0}
    assert admin.import_roster("first,last,alias\nJon,Smith,jsmith\n", WHO) == {
        "added": 0, "updated": 1}
    players = {p["alias"]: p for p in admin.players_view()}
    assert players["jsmith"]["first_name"] == "Jon"
    assert players["akoval"]["address"] == alice.address      # kept on update
    assert node.resolve("akoval") == alice.address


@pytest.mark.parametrize("text, problem", [
    ("name,alias\nx,y\n", "header"),
    ("first,last,alias\nA,B,1bad\n", "line 2"),
    ("first,last,alias\nA,B,admin\n", "reserved"),
    ("first,last,alias,address\nA,B,ok_one,cc123\n", "address"),
])
def test_bad_rosters(setup, text: str, problem: str) -> None:
    admin, _, _ = setup
    with pytest.raises(AdminError, match=problem):
        admin.import_roster(text, WHO)


def test_only_aliases_in_public(setup, tmp_path: Path) -> None:
    """Real names must never reach the projector or public pages."""
    admin, node, _ = setup
    alice = Player()
    admin.add_player("akoval", "Alexandra", "Kovalenko", alice.address, WHO)
    mine(node.chain, alice.address)
    client = TestClient(web.make_web_app(node))
    dashboard = client.get("/api/dashboard").text
    assert "akoval" in dashboard
    for page_path in ("/api/dashboard", f"/address/{alice.address}", "/address/akoval",
                      "/blocks", "/block/1"):
        text = client.get(page_path).text
        assert "Alexandra" not in text and "Kovalenko" not in text, page_path
    assert client.get("/api/address/akoval").json()["address"] == alice.address


def test_rename_and_remove_player(setup) -> None:
    admin, node, _ = setup
    alice = Player()
    admin.add_player("akoval", "A", "K", alice.address, WHO)
    admin.rename_player("akoval", "koval2", WHO)
    assert node.resolve("koval2") == alice.address and node.resolve("akoval") is None
    with pytest.raises(AdminError, match="taken"):
        admin.add_player("koval2", "X", "Y", "", WHO)
    admin.remove_player("koval2", WHO)
    assert node.resolve("koval2") is None


# ---------- Coins from CENTRAL_BANK ----------

def test_airdrop(setup) -> None:
    admin, node, _ = setup
    alice = Player()
    admin.add_player("akoval", "A", "K", alice.address, WHO)
    with pytest.raises(AdminError, match="does not have"):
        admin.airdrop("akoval", "5", "welcome", WHO)
    mine(node.chain, node.chain.system_addresses["CENTRAL_BANK"])
    txid = admin.airdrop("akoval", "5", "welcome", WHO)
    mine_pool(node)
    assert node.chain.ledger.balance(alice.address) == 5 * COIN
    assert node.tx_info(txid)["memo"] == "welcome"
    with pytest.raises(AdminError, match="alias"):
        admin.airdrop("nobody", "1", "", WHO)


# ---------- Snapshot, restore, reset ----------

def test_snapshot_and_restore(setup) -> None:
    admin, node, _ = setup
    mine(node.chain, Player().address)
    admin.db.save_block(node.chain.tip.block, 1)
    admin.snapshot("at-one", WHO)
    for height in (2, 3):
        mine(node.chain, Player().address)
        admin.db.save_block(node.chain.tip.block, height)
    admin.restore("at-one", WHO)
    assert node.chain.height == 1
    names = [s["name"] for s in admin.snapshots_view()]
    assert "at-one" in names and len(names) == 2     # plus the safety copy of "before"
    with pytest.raises(AdminError):
        admin.snapshot("at-one", WHO)                # names are never overwritten
    with pytest.raises(AdminError):
        admin.restore("../etc", WHO)


def test_reset(setup) -> None:
    admin, node, _ = setup
    alice = Player()
    admin.add_player("akoval", "A", "K", alice.address, WHO)
    admin.add_rig("pi03", "dedicated", "", WHO)
    mine(node.chain, alice.address)
    old_id = node.chain.chain_id
    with pytest.raises(AdminError, match="RESET"):
        admin.reset("yes", WHO)
    new_id = admin.reset("RESET", WHO)
    assert new_id != old_id and node.chain.chain_id == new_id and node.chain.height == 0
    assert node.chain.ledger.balance(alice.address) == 0
    assert node.resolve("akoval") == alice.address          # roster kept
    assert "pi03" in node.pool.rigs                           # rigs kept
    assert admin.db.get_meta("chain_id") == new_id
    assert dbmod.load_chain(admin.db).chain_id == new_id      # survives a restart
    assert any(item["action"] == "RESET" for item in admin.log_view())
    assert len(admin.snapshots_view()) == 1                   # taken before the reset


# ---------- The admin site's locks ----------

TOKEN = "test-admin-token-0123456789abcdef"


def admin_client(setup, tmp_path: Path, ip: str, https: bool = True,
                 allow: str = "10.0.0.0/8\n") -> TestClient:
    admin, node, _ = setup
    allow_file = tmp_path / "admin_allow.txt"
    allow_file.write_text(allow)
    app = web.make_web_app(node)
    adminweb.install(app, admin, adminweb.AdminAuth(TOKEN, adminweb.AllowList(allow_file), True))
    base = "https://testserver" if https else "http://testserver"
    return TestClient(app, base_url=base, client=(ip, 5000))


def test_ip_not_on_allowlist(setup, tmp_path: Path) -> None:
    client = admin_client(setup, tmp_path, "192.168.1.50")
    assert client.get("/admin").status_code == 403
    r = client.get("/admin/api/status", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 403 and "allowlist" in r.json()["error"]


def test_plain_http_refused_except_from_the_server(setup, tmp_path: Path) -> None:
    client = admin_client(setup, tmp_path, "10.1.2.3", https=False)
    r = client.get("/admin/api/status", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 403 and "HTTPS" in r.json()["error"]
    local = admin_client(setup, tmp_path, "127.0.0.1", https=False, allow="")
    assert local.get("/admin/api/status",
                     headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_token_login_session_and_csrf(setup, tmp_path: Path) -> None:
    client = admin_client(setup, tmp_path, "10.1.2.3")
    assert client.get("/admin/api/status").status_code == 401
    assert client.post("/admin/api/login", json={"token": "wrong"}).status_code == 401
    r = client.post("/admin/api/login", json={"token": TOKEN})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
    assert client.get("/admin/api/status").status_code == 200
    # A POST without our header might come from another web site: refused.
    assert client.post("/admin/api/pause", json={"paused": True}).status_code == 403
    r = client.post("/admin/api/pause", json={"paused": True},
                    headers={"X-ClassCoin-Admin": "1"})
    assert r.status_code == 200
    client.post("/admin/api/logout", headers={"X-ClassCoin-Admin": "1"})
    assert client.get("/admin/api/status").status_code == 401


def test_login_rate_limit(setup, tmp_path: Path) -> None:
    client = admin_client(setup, tmp_path, "10.1.2.3")
    codes = [client.post("/admin/api/login", json={"token": "x"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_allowlist_file_is_read_again_when_it_changes(tmp_path: Path) -> None:
    path = tmp_path / "admin_allow.txt"
    allow = adminweb.AllowList(path)
    assert allow.allowed("127.0.0.1") and not allow.allowed("10.0.0.5")   # no file
    path.write_text("# instructor\n10.0.0.5\nnot-an-ip\n")
    assert allow.allowed("10.0.0.5") and not allow.allowed("10.0.0.6")
    assert allow.problems and "line 3" in allow.problems[0]
    path.write_text("10.0.0.0/24\n")
    os.utime(path, (time.time() + 5, time.time() + 5))     # make sure the mtime moves
    assert allow.allowed("10.0.0.6")


def test_token_file(tmp_path: Path) -> None:
    path = tmp_path / "admin_token"
    token = adminweb.load_or_make_token(path)
    assert len(token) >= 32 and adminweb.load_or_make_token(path) == token
    assert path.stat().st_mode & 0o777 == 0o640


def test_admin_api_errors_are_plain_english(setup, tmp_path: Path) -> None:
    client = admin_client(setup, tmp_path, "10.1.2.3")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    r = client.post("/admin/api/params", json={"changes": {"block_reward": "lots"}},
                    headers=headers)
    assert r.status_code == 400 and "coin amount" in r.json()["error"]


# ---------- coinctl against a real daemon ----------

def test_coinctl_end_to_end(tmp_path: Path) -> None:
    from daemon_helpers import RIG_KEY, Daemon, wait_for
    from fake_miner import FakeMiner

    d = Daemon(tmp_path)
    d.start()
    try:
        def ctl(*args: str) -> str:
            result = subprocess.run(
                [sys.executable, str(ROOT / "coinctl.py"), "--server",
                 f"http://127.0.0.1:{d.web_port}", "--token-file", str(d.data_dir / "admin_token"),
                 *args], capture_output=True, text=True, timeout=30)
            return result.stdout + result.stderr

        assert "rigs.toml" not in ctl("status") and "pi01" in ctl("rig", "list")
        key = ctl("rig", "add", "pi05").strip().splitlines()[-1]
        miner = FakeMiner("127.0.0.1", d.port)
        assert miner.login("pi05.x", key)["result"] is True       # the new key works
        miner.close()
        ctl("rig", "key", "pi05")
        again = FakeMiner("127.0.0.1", d.port)
        assert again.login("pi05.x", key)["result"] is not True   # the old key does not
        again.close()

        old_chain = json.loads(run_http(f"http://127.0.0.1:{d.web_port}/api/info"))["chain_id"]
        rig = FakeMiner("127.0.0.1", d.port)
        rig.login("pi01.x", RIG_KEY)
        job = rig.wait_job()
        out = ctl("reset", "--confirm", "RESET")
        assert "Reset done" in out, out
        new_job = rig.wait_job(newer_than=job)                    # same connection, new work
        assert new_job.clean is True
        assert rig.submit(new_job, rig.solve(new_job))["result"] is True
        wait_for(lambda: d.height() >= 1, 10, "first block on the new chain")
        info = json.loads(run_http(f"http://127.0.0.1:{d.web_port}/api/info"))
        assert info["chain_id"] != old_chain and info["height"] >= 1
        rig.close()
        assert "Error" in ctl("reset", "--confirm", "nope")
    finally:
        d.stop()
    # After a restart, the reset chain is the one that comes back.
    d.start()
    try:
        info = json.loads(run_http(f"http://127.0.0.1:{d.web_port}/api/info"))
        assert info["chain_id"] != old_chain
    finally:
        d.stop()


def run_http(url: str) -> str:
    import urllib.request
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.read().decode()


def test_dashboard_shows_happening_now_and_recent_changes(setup) -> None:
    admin, node, _ = setup
    now = int(time.time())
    admin.schedule({"block_reward": "100"}, now, now + 900, "gold rush", WHO)
    admin.tick(now)
    mine_pool(node)
    data = node.dashboard()
    assert data["happening"] == [{"note": "gold rush", "changes": "block_reward = 100 coins",
                                  "end_at": now + 900}]
    assert data["recent_changes"][0] == {"height": 1, "name": "block_reward",
                                         "old": "50 coins", "new": "100 coins"}


def test_stopping_with_a_live_dashboard_is_clean(tmp_path: Path) -> None:
    """A browser watching /events must not cause a traceback when classcoind stops."""
    import threading

    import httpx
    from daemon_helpers import Daemon, wait_for

    d = Daemon(tmp_path)
    d.start()
    lines: list[str] = []

    def watch() -> None:
        try:
            with httpx.stream("GET", f"http://127.0.0.1:{d.web_port}/events", timeout=30) as r:
                for line in r.iter_lines():
                    lines.append(line)
        except httpx.HTTPError:
            pass

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    wait_for(lambda: any("hello" in line for line in lines), 10, "SSE hello")
    d.stop()
    thread.join(timeout=10)
    assert "Traceback" not in d.log()
    assert "Exception in ASGI application" not in d.log()
