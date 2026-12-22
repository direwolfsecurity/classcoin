"""Limited tokens, the module API, Pi join codes, log-in links, one roster for all servers."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import access
import adminweb
import db as dbmod
import joinweb
import moduleapi
import playerweb
import stratum
import tx as txmod
import web
from admin import Admin, AdminError, Who
from game.economy import Game
from game.players import check_password
from helpers import SYSTEM, Player, new_chain
from node import Node
from stratum import StratumServer

WHO = Who("test", "127.0.0.1")
ADMIN_TOKEN = "admin-token-0123456789abcdef-xyz"


class Server:
    """One ClassCoin server, without the network."""

    def __init__(self, folder: Path) -> None:
        boss = Player()
        c = new_chain(boss)
        self.db = dbmod.Database(folder / "chain.db")
        dbmod.start_chain(self.db, c.block_at(0))
        self.node = Node(c, self.db)
        self.node.pool = StratumServer(c, self.db, {}, 1, 4096)
        self.node.pool.port = lambda: 3333
        keys = {"admin": txmod.private_key_to_hex(boss.key)}
        for name, player in SYSTEM.items():
            keys[name] = txmod.private_key_to_hex(player.key)
        self.admin = Admin(self.node, keys, folder, 1)
        self.node.game = Game(self.node, keys)
        self.app = web.make_web_app(self.node)
        allow = folder / "allow.txt"
        allow.write_text("10.0.0.5\n")
        adminweb.install(self.app, self.admin,
                         adminweb.AdminAuth(ADMIN_TOKEN, adminweb.AllowList(allow), True))
        playerweb.install(self.app, self.node.game)
        self.tokens = access.ApiTokens(self.db, self.admin)
        self.codes = access.JoinCodes(self.db, self.admin)
        joinweb.install(self.app, self.codes)
        moduleapi.install(self.app, self.tokens)

    def web(self, ip: str = "127.0.0.1", scheme: str = "http") -> TestClient:
        return TestClient(self.app, base_url=f"{scheme}://classcoin.lab:8080", client=(ip, 5000))

    def headers(self, *scopes: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens.add('robot', list(scopes), WHO)}"}


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)


# ---------- Limited tokens ----------

def test_token_is_hashed_and_limited(server: Server) -> None:
    client = server.web()
    head = server.headers("read")
    assert head["Authorization"][7:] not in json.dumps(server.tokens.view())
    assert client.get("/module/v1/status", headers=head).status_code == 200
    assert client.put("/module/v1/players", headers=head, json={"players": []}).status_code == 403
    assert client.post("/module/v1/rigs/join", headers=head, json={}).status_code == 403


def test_limited_token_can_never_use_the_admin_api(server: Server) -> None:
    client = server.web()
    head = server.headers(*access.SCOPES)
    for path in ("status", "players/export", "tokens"):
        assert client.get(f"/admin/api/{path}", headers=head).status_code == 401
    assert client.post("/admin/api/reset", headers=head, json={"confirm": "RESET"}).status_code == 401


def test_module_api_needs_https_and_an_allowed_ip(server: Server) -> None:
    head = server.headers("read")
    assert server.web("10.0.0.9", "https").get("/module/v1/info", headers=head).status_code == 403
    assert server.web("10.0.0.5", "http").get("/module/v1/info", headers=head).status_code == 403
    good = server.web("10.0.0.5", "https").get("/module/v1/info", headers=head)
    assert good.status_code == 200 and good.json()["pool_port"] == 3333


def test_wrong_and_removed_tokens(server: Server) -> None:
    client = server.web()
    assert client.get("/module/v1/info").status_code == 401
    head = server.headers("read")
    server.tokens.remove("robot", WHO)
    assert client.get("/module/v1/info", headers=head).status_code == 401
    with pytest.raises(AdminError):
        server.tokens.add("robot", ["everything"], WHO)


def test_restore_does_not_bring_a_removed_token_back(server: Server) -> None:
    head = server.headers("read")
    server.admin.snapshot("before", WHO)
    server.tokens.remove("robot", WHO)
    server.admin.restore("before", WHO)
    assert server.web().get("/module/v1/info", headers=head).status_code == 401


# ---------- One roster ----------

def test_roster_sync_adds_updates_and_skips(server: Server) -> None:
    client = server.web()
    head = server.headers("read", "players")
    server.admin.add_player("oldtimer", "Old", "Timer", "", WHO)
    mine, other = Player().address, Player().address
    first = client.put("/module/v1/players", headers=head, json={"players": [
        {"alias": "Neo", "address": mine}, {"alias": "neo"}, {"alias": "7up"},
        {"alias": "trinity", "address": mine}, {"alias": "tank"}]}).json()
    assert first["added"] == ["neo", "tank"]
    assert [s["alias"] for s in first["skipped"]] == ["neo", "7up", "trinity"]
    assert "oldtimer" in first["not_in_list"] and server.admin._find_player("oldtimer")
    again = client.put("/module/v1/players", headers=head, json={"players": [
        {"alias": "neo"}, {"alias": "tank", "address": other}]}).json()
    assert again["added"] == [] and again["changed"] == ["tank"]
    players = {p["alias"]: p["address"] for p in
               client.get("/module/v1/players", headers=head).json()["players"]}
    assert players["neo"] == mine and players["tank"] == other       # no address = keep the old one
    assert "Timer" not in client.get("/module/v1/players", headers=head).text


def test_dots_in_a_player_name(server: Server) -> None:
    """ForgeRange allows dots in a name, so we do too. The name is also a flag file name."""
    client = server.web()
    head = server.headers("read", "players")
    result = client.put("/module/v1/players", headers=head, json={"players": [
        {"alias": "A.B.Smith"}, {"alias": ".hidden"}, {"alias": ".."}, {"alias": "a/b"}]}).json()
    assert result["added"] == ["a.b.smith"]
    assert [s["alias"] for s in result["skipped"]] == [".hidden", "..", "a/b"]
    ticket = client.post("/module/v1/players/a.b.smith/enter", headers=head)
    welcome = client.get(ticket.json()["path"]) if ticket.status_code == 200 else ticket
    assert welcome.status_code == 200 and 'url=/player/a.b.smith"' in welcome.text
    assert client.get("/player/a.b.smith").status_code == 200


def test_same_password_on_the_next_server(server: Server, tmp_path: Path) -> None:
    folder = tmp_path / "second"
    folder.mkdir()
    second = Server(folder)
    server.admin.add_player("neo", "Thomas", "A", Player().address, WHO)
    password = server.admin.set_password("neo", WHO)
    second.admin.import_roster(server.admin.export_roster(WHO), WHO)
    copied = second.admin._find_player("neo")
    assert check_password(password, copied["password_hash"])
    assert copied["address"] == server.admin._find_player("neo")["address"]
    # A password the player has there already is never replaced.
    changed = second.admin.set_password("neo", WHO)
    second.admin.import_roster(server.admin.export_roster(WHO), WHO)
    assert check_password(changed, second.admin._find_player("neo")["password_hash"])
    with pytest.raises(AdminError):
        second.admin.import_roster("first,last,alias,password_hash\na,b,tank,secret\n", WHO)


# ---------- Log-in links ----------

def test_log_in_link_works_once(server: Server) -> None:
    server.admin.add_player("neo", "", "", "", WHO)
    head = server.headers("players")
    path = server.web().post("/module/v1/players/neo/enter", headers=head).json()["path"]
    student = server.web("10.0.0.77")
    welcome = student.get(path)
    assert welcome.status_code == 200 and 'url=/player/neo"' in welcome.text
    assert "samesite=strict" in welcome.headers["set-cookie"].lower()
    assert student.get("/api/me").json()["result"]["alias"] == "neo"
    thief = server.web("10.0.0.78")
    assert thief.get(path).status_code == 404 and thief.get("/api/me").status_code == 401
    assert server.web().post("/module/v1/players/nobody/enter", headers=head).status_code == 404


def test_log_in_link_gets_too_old(server: Server, monkeypatch) -> None:
    server.admin.add_player("neo", "", "", "", WHO)
    ticket = server.app.state.player_sessions.new_ticket("neo")
    later = playerweb.time.time() + playerweb.TICKET_SECONDS + 1
    monkeypatch.setattr(playerweb.time, "time", lambda: later)
    assert server.web().get(f"/enter/{ticket}").status_code == 404


# ---------- Join codes ----------

def test_join_makes_the_rig_and_works_once(server: Server) -> None:
    code = server.codes.new("miner1", "dedicated", "", WHO)
    client = server.web("10.0.0.20")
    script = client.get(f"/join/{code}")
    assert script.status_code == 200 and "@" not in script.text.replace("$@", "")
    assert 'POOL="classcoin.lab:3333" RIG_ID="miner1"' in script.text
    assert subprocess.run(["bash", "-n"], input=script.text, text=True).returncode == 0
    assert server.admin.db.all_rigs() == []                       # reading it uses nothing up
    key = client.post(f"/join/{code}/key").text.strip()
    assert server.node.pool.rigs["miner1"].key_hash == stratum.hash_rig_key(key)
    assert client.post(f"/join/{code}/key").status_code == 404
    assert client.get(f"/join/{code}").status_code == 404


def test_join_again_gives_a_new_key_and_keeps_settings(server: Server) -> None:
    server.admin.add_rig("miner1", "dedicated", "", WHO)
    server.admin.update_rig("miner1", {"payout_pct": "250"}, WHO)
    old_code = server.codes.new("miner1", "dedicated", "", WHO)
    code = server.codes.new("miner1", "dedicated", "", WHO)
    assert server.codes.look(old_code) is None                    # the newest code wins
    key = server.codes.use(code, "10.0.0.20")["key"]
    rig = server.node.pool.rigs["miner1"]
    assert rig.key_hash == stratum.hash_rig_key(key) and rig.payout_pct == 250


def test_join_codes_expire_and_cannot_be_guessed(server: Server, monkeypatch) -> None:
    client = server.web("10.0.0.20")
    for _ in range(10):
        assert client.get("/join/aaaa-bbbb-cccc").status_code == 404
    assert client.get("/join/aaaa-bbbb-cccc").status_code == 429
    code = server.codes.new("miner1", "dedicated", "", WHO)
    later = access.time.time() + access.JOIN_SECONDS + 1
    monkeypatch.setattr(access.time, "time", lambda: later)
    assert server.codes.look(code) is None


def test_join_script_refuses_a_strange_host(server: Server) -> None:
    code = server.codes.new("miner1", "dedicated", "", WHO)
    bad = server.web().get(f"/join/{code}", headers={"Host": 'x";reboot;"'})
    assert bad.status_code == 400


def test_prepare_a_pi_before_it_is_a_rig(server) -> None:
    script = server.web().get("/pi", headers={"Host": "classcoin.lab:8080"}).text
    assert 'site="http://classcoin.lab:8080"' in script and 'POOL="classcoin.lab:' in script
    assert "SCREEN_ONLY=1" in script and "@" not in script and "RIG_KEY" not in script
    assert server.web().get("/pi", headers={"Host": 'x";reboot;"'}).status_code == 400



def test_admin_gets_the_whole_join_line(server: Server) -> None:
    server.app.state.public_host = "classcoin.lab"
    reply = server.web().post("/admin/api/rigs/miner1/join", json={},
                              headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).json()["result"]
    assert reply["command"] == f"curl -fsS http://classcoin.lab:8080/join/{reply['code']} | sudo bash"


# ---------- Service checks ----------

def test_health_pause_never_undoes_the_instructor(server: Server) -> None:
    server.admin.add_rig("miner1", "dedicated", "", WHO)
    client = server.web()
    head = server.headers("pause", "read")
    url = "/module/v1/rigs/miner1/health"
    assert client.post(url, headers=head, json={"ok": False}).json()["changed"] is True
    assert client.post(url, headers=head, json={"ok": False}).json()["changed"] is False
    assert client.get("/module/v1/status", headers=head).json()["items"] == [
        {"name": "miner1", "state": "paused by a service check"}]
    server.admin.update_rig("miner1", {"paused": "true"}, WHO)
    client.post(url, headers=head, json={"ok": True})
    rig = server.node.pool.rigs["miner1"]
    assert rig.paused and not rig.health_paused
    assert client.post("/module/v1/rigs/nope/health", headers=head,
                       json={"ok": True}).status_code == 404
