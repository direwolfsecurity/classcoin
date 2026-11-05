"""Phase 6a: flags, King of the Hill payouts, collectors, collect, player login."""
from __future__ import annotations

import json
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db as dbmod
import params
import playerweb
import stratum
import tx as txmod
import web
from admin import Admin, Who
from game import rigs as rigmod
from game.economy import Game
from game.players import GameError, check_password, hash_password
from helpers import SYSTEM, Player, mine, new_chain
from node import Node
from stratum import StratumServer
from tx import COIN

ROOT = Path(__file__).resolve().parent.parent
WHO = Who("test", "127.0.0.1")
FEE = COIN // 100


class World:
    """A chain, node, pool, admin and game, all in memory."""

    def __init__(self, folder: Path) -> None:
        self.admin_player = Player()
        self.chain = new_chain(self.admin_player)
        self.db = dbmod.Database(folder / "chain.db")
        dbmod.start_chain(self.db, self.chain.block_at(0))
        self.node = Node(self.chain, self.db)
        self.node.pool = StratumServer(self.chain, self.db, {}, 1, 4096)
        self.keys = {"admin": txmod.private_key_to_hex(self.admin_player.key)}
        for name, player in SYSTEM.items():
            self.keys[name] = txmod.private_key_to_hex(player.key)
        self.admin = Admin(self.node, self.keys, folder, 1)
        self.game = Game(self.node, self.keys)
        self.node.game = self.game
        self.wallets: dict[str, Player] = {}
        # Most tests want plain King of the Hill. The 6c tests turn protection back on.
        self.c.params.values["new_player_shield_days"] = 0

    @property
    def c(self):
        return self.node.chain

    def add_rig(self, rig_id: str = "pi01", **fields: str) -> None:
        self.admin.add_rig(rig_id, "dedicated", "", WHO)
        if fields:
            self.admin.update_rig(rig_id, fields, WHO)

    def add_player(self, alias: str) -> Player:
        wallet = Player()
        self.admin.add_player(alias, alias.title(), "Test", wallet.address, WHO)
        self.wallets[alias] = wallet
        return wallet

    def plant(self, rig_id: str, aliases: list[str], since_ago: int = 0) -> None:
        """Report flags, then pretend we first saw them `since_ago` seconds ago."""
        self.game.on_flags(rig_id, [{"name": a, "token": self.game.tokens.token(a)}
                                    for a in aliases])
        if since_ago:
            self.db.conn.execute("UPDATE rig_flags SET since = since - ? WHERE rig_id = ?",
                                 (since_ago, rig_id))
            self.db.conn.commit()

    def rig_block(self, rig_id: str = "pi01") -> None:
        """A rig finds a block: coinbase to MINE_ESCROW, then the game pays out."""
        mine(self.c, self.c.system_addresses["MINE_ESCROW"], self.node.mempool.txs(),
             memo=f"rig:{rig_id} x:00000000")
        self.node.block_added(self.c.tip.block, "tip")

    def mine_pool(self) -> None:
        mine(self.c, Player().address, self.node.mempool.txs())
        self.node.block_added(self.c.tip.block, "tip")

    def collector(self, alias: str) -> int:
        return self.game.store.state(alias)["collector"]

    def balance(self, name: str) -> int:
        return self.c.ledger.balance(self.c.system_addresses[name])


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


# ---------- Judging flags ----------

def test_only_real_players_with_the_right_token_count(w: World) -> None:
    w.add_player("jsmith")
    w.add_player("akoval")
    reported = [
        {"name": "jsmith", "token": w.game.tokens.token("jsmith")},       # good
        {"name": "akoval", "token": "0" * 64},                            # wrong token
        {"name": "ghost", "token": w.game.tokens.token("ghost")},         # not a player
        {"name": "JSMITH", "token": w.game.tokens.token("jsmith")},       # a copy
    ]
    assert w.game.judge_flags(reported) == ["jsmith"]


def test_spoofing_lab_toggle(w: World) -> None:
    """check_flag_tokens off: any REAL player's name counts, token or not."""
    w.add_player("akoval")
    w.c.params.values["check_flag_tokens"] = False
    assert w.game.judge_flags([{"name": "akoval", "token": "nope"},
                               {"name": "ghost", "token": ""}]) == ["akoval"]


def test_rotating_the_secret_kills_every_flag(w: World) -> None:
    w.add_player("jsmith")
    old = w.game.tokens.token("jsmith")
    w.admin.rotate_flag_secret(WHO)
    assert w.game.judge_flags([{"name": "jsmith", "token": old}]) == []


def test_takeover_is_logged_and_announced(w: World) -> None:
    w.add_rig()
    w.add_player("jsmith")
    w.add_player("akoval")
    queue = w.node.feed.subscribe()
    w.plant("pi01", ["jsmith"])
    assert set(w.game.store.flags("pi01")) == {"jsmith"}
    w.plant("pi01", ["akoval"])                       # jsmith's file was swapped for akoval's
    assert set(w.game.store.flags("pi01")) == {"akoval"}
    feed = w.game.feed_view()
    assert feed[0]["kind"] == "takeover" and feed[0]["alias"] == "akoval"
    assert feed[0]["other"] == "jsmith"
    texts = [data["text"] for name, data in
             [queue.get_nowait() for _ in range(queue.qsize())] if name == "announce"]
    assert any(text.startswith("AKOVAL KNOCKED JSMITH OFF PI01") for text in texts)


def test_hold_time_is_server_side(w: World) -> None:
    """Re-reporting a flag keeps its original start time; it never resets the timer."""
    w.add_rig()
    w.add_player("jsmith")
    w.plant("pi01", ["jsmith"], since_ago=600)
    first = w.game.store.flags("pi01")["jsmith"]
    w.plant("pi01", ["jsmith"])
    assert w.game.store.flags("pi01")["jsmith"] == first
    assert w.game.holders_view()["pi01"][0]["minutes"] == 10


# ---------- Split math ----------

def test_split_always_adds_up() -> None:
    for _ in range(300):
        count = random.randint(1, 6)
        holders = [rigmod.Holder(f"p{i}", 1000 + i) for i in range(count)]
        amount = random.randint(0, 10**12)
        weights = [random.randint(0, 120) for _ in range(count)]
        shares = rigmod.split(amount, holders, weights)
        assert sum(shares.values()) == amount and all(v >= 0 for v in shares.values())


def test_split_modes() -> None:
    now = 100_000
    holders = [rigmod.Holder("old", now - 200 * 60), rigmod.Holder("mid", now - 30 * 60),
               rigmod.Holder("new", now)]
    assert rigmod.weights(holders, "time_weighted", now, 120, []) == [120, 30, 1]
    assert rigmod.weights(holders, "ranked", now, 120, [50, 30, 20]) == [50, 30, 20]
    assert rigmod.weights(holders[:2], "ranked", now, 120, [50, 30, 20]) == [50, 30]
    assert rigmod.weights(holders, "king", now, 120, []) == [100, 0, 0]
    shares = rigmod.split(100 * COIN, holders, [50, 30, 20])
    assert shares == {"old": 50 * COIN, "mid": 30 * COIN, "new": 20 * COIN}


def test_max_flags_counts_the_oldest(w: World) -> None:
    flags = {"a": 30, "b": 10, "c": 20}
    assert [h.alias for h in rigmod.counted_holders(flags, 2)] == ["b", "c"]


# ---------- Payouts ----------

def test_rig_block_pays_baseline_and_holders(w: World) -> None:
    w.add_rig()
    w.add_player("jsmith")
    w.add_player("akoval")
    w.add_player("idle")
    w.c.params.values["split_mode"] = "ranked"
    w.c.params.values["ranked_split"] = [60, 40]
    w.plant("pi01", ["jsmith"], since_ago=600)
    w.plant("pi01", ["jsmith", "akoval"])
    w.rig_block()
    base = w.c.params.get("baseline_income_per_block")
    rest = 50 * COIN - 3 * base
    assert w.collector("idle") == base                       # no flags: baseline only
    assert w.collector("jsmith") == base + rest * 60 // 100   # oldest flag: 60%
    assert w.collector("akoval") == base + rest * 40 // 100
    assert sum(w.collector(a) for a in ("jsmith", "akoval", "idle")) == 50 * COIN


def test_no_flags_means_the_house_wins(w: World) -> None:
    w.add_rig()
    w.add_player("jsmith")
    w.rig_block()
    w.mine_pool()                                            # mines the sweep
    base = w.c.params.get("baseline_income_per_block")
    assert w.collector("jsmith") == base
    assert w.balance("CENTRAL_BANK") == 50 * COIN - base
    assert w.game.escrow_check()["ok"]


def test_blackout_rig_pays_nobody(w: World) -> None:
    w.add_rig("pi01", blackout="true")
    w.add_player("jsmith")
    w.plant("pi01", ["jsmith"])
    w.rig_block()
    w.mine_pool()
    assert w.collector("jsmith") == 0
    assert w.balance("CENTRAL_BANK") == 50 * COIN


def test_collector_cap_overflow_goes_to_the_bank(w: World) -> None:
    w.add_rig()
    w.add_player("jsmith")
    w.c.params.values["collector_cap"] = 10 * COIN
    w.plant("pi01", ["jsmith"])
    w.rig_block()
    w.mine_pool()
    assert w.collector("jsmith") == 10 * COIN
    assert w.balance("CENTRAL_BANK") == 40 * COIN


def test_payout_multiplier_paid_by_central_bank(w: World) -> None:
    w.add_rig("pi-slow", payout_pct="200")
    w.add_player("jsmith")
    w.c.params.values["baseline_income_per_block"] = 0
    w.plant("pi-slow", ["jsmith"])
    w.rig_block("pi-slow")                       # bank is empty: bonus skipped, warning
    assert w.collector("jsmith") == 50 * COIN
    assert "could not pay" in w.game.escrow_check()["warnings"][0]
    mine(w.c, w.c.system_addresses["CENTRAL_BANK"])           # fund the bank
    w.rig_block("pi-slow")
    assert w.collector("jsmith") == 150 * COIN                # 50 + 50 + 50 bonus
    w.mine_pool()
    assert w.game.escrow_check()["ok"]


def test_payout_under_100_percent_keeps_some_for_the_bank(w: World) -> None:
    w.add_rig("pi01", payout_pct="50")
    w.add_player("jsmith")
    w.c.params.values["baseline_income_per_block"] = 0
    w.plant("pi01", ["jsmith"])
    w.rig_block()
    w.mine_pool()
    assert w.collector("jsmith") == 25 * COIN
    assert w.balance("CENTRAL_BANK") == 25 * COIN


def test_escrow_always_covers_collectors(w: World) -> None:
    """The promise, over many random blocks and flag changes."""
    w.add_rig()
    for alias in ("a1", "a2", "a3", "a4", "a5"):
        w.add_player(alias)
    for _ in range(25):
        w.plant("pi01", random.sample(["a1", "a2", "a3", "a4", "a5"], random.randint(0, 5)))
        w.rig_block()
        check = w.game.escrow_check()
        assert check["ok"], check


def test_each_block_is_paid_only_once(w: World) -> None:
    w.add_rig()
    w.add_player("jsmith")
    w.rig_block()
    before = w.collector("jsmith")
    w.game.on_block(w.c.tip.block, w.c.height)
    assert w.collector("jsmith") == before


# ---------- Collect ----------

def signed_collect(w: World, wallet: Player, when: int | None = None) -> tuple:
    request = {"action": "collect", "address": wallet.address,
               "time": int(time.time()) if when is None else when}
    return request, wallet.pubkey, txmod.sign_game_request(wallet.key, request, w.c.chain_id)


def test_collect_moves_coins_to_the_vault(w: World) -> None:
    w.add_rig()
    wallet = w.add_player("jsmith")
    w.plant("pi01", ["jsmith"])
    w.rig_block()
    owed = w.collector("jsmith")
    result = w.game.collect(*signed_collect(w, wallet))
    assert result["amount"] == owed and w.collector("jsmith") == 0
    w.mine_pool()
    assert w.c.ledger.balance(wallet.address) == owed


def test_vault_limits_collecting(w: World) -> None:
    w.add_rig()
    wallet = w.add_player("jsmith")
    w.c.params.values["vault_capacity"] = [20 * COIN]
    w.plant("pi01", ["jsmith"])
    w.rig_block()
    result = w.game.collect(*signed_collect(w, wallet))
    assert result["amount"] == 20 * COIN and result["left"] > 0    # only fills the vault
    with pytest.raises(GameError, match="vault is full"):
        w.game.collect(*signed_collect(w, wallet, int(time.time()) - 1))


def test_coins_from_players_are_never_blocked(w: World) -> None:
    """A full vault only blocks COLLECTING. Transfers in always work."""
    w.add_rig()
    wallet = w.add_player("jsmith")
    w.c.params.values["vault_capacity"] = [1 * COIN]
    donor = Player()
    mine(w.c, donor.address)
    t = txmod.make_transfer(donor.key, wallet.address, 30 * COIN, FEE, 0, w.c.chain_id)
    w.node.submit_tx(t.to_dict())
    w.mine_pool()
    assert w.c.ledger.balance(wallet.address) == 30 * COIN


@pytest.mark.parametrize("problem", ["replay", "old", "wrong_key", "message_sig",
                                     "not_linked", "empty", "action"])
def test_bad_collect_requests(w: World, problem: str) -> None:
    w.add_rig()
    wallet = w.add_player("jsmith")
    w.plant("pi01", ["jsmith"])
    w.rig_block()
    request, pubkey, sig = signed_collect(w, wallet)
    if problem == "replay":
        w.game.collect(request, pubkey, sig)
        w.game.store.set_collector("jsmith", 5 * COIN)
    elif problem == "old":
        request, pubkey, sig = signed_collect(w, wallet, int(time.time()) - 3600)
    elif problem == "wrong_key":
        sig = txmod.sign_game_request(Player().key, request, w.c.chain_id)
    elif problem == "message_sig":
        # A signed MESSAGE with the same JSON can never pass as a game request.
        text = json.dumps(request, sort_keys=True, separators=(",", ":"))
        sig = txmod.sign_message(wallet.key, text, w.c.chain_id)
    elif problem == "not_linked":
        stranger = Player()
        request, pubkey, sig = signed_collect(w, stranger)
    elif problem == "empty":
        w.game.store.set_collector("jsmith", 0)
    else:
        request = dict(request, action="steal")
        sig = txmod.sign_game_request(wallet.key, request, w.c.chain_id)
    with pytest.raises(GameError):
        w.game.collect(request, pubkey, sig)


# ---------- Passwords and reset ----------

def test_password_hashing() -> None:
    stored = hash_password("correct horse")
    assert stored.startswith("scrypt$") and "correct horse" not in stored
    assert check_password("correct horse", stored)
    assert not check_password("wrong", stored) and not check_password("x", "garbage")


def test_starting_passwords(w: World) -> None:
    w.add_player("jsmith")
    w.add_player("akoval")
    handed_out = w.admin.passwords_for_new_players(WHO)
    assert sorted(handed_out) == ["akoval", "jsmith"]
    assert w.admin.passwords_for_new_players(WHO) == {}       # only players with none
    player = w.game.roster()["jsmith"]
    assert check_password(handed_out["jsmith"], player["password_hash"])


def test_reset_wipes_game_but_keeps_players(w: World) -> None:
    w.add_rig()
    w.add_player("jsmith")
    w.admin.set_password("jsmith", WHO)
    old_token = w.game.tokens.token("jsmith")
    w.plant("pi01", ["jsmith"])
    w.rig_block()
    w.admin.reset("RESET", WHO)
    assert w.game.store.all_flags() == {} and w.game.store.total_owed() == 0
    assert w.game.tokens.token("jsmith") != old_token          # old flag files are dead
    assert w.game.roster()["jsmith"]["password_hash"] != ""     # account kept


# ---------- Player web pages ----------

def player_client(w: World) -> TestClient:
    app = web.make_web_app(w.node)
    playerweb.install(app, w.game)
    return TestClient(app, base_url="https://testserver")


H = {"X-ClassCoin-Player": "1"}


def test_login_and_private_page(w: World) -> None:
    w.add_player("jsmith")
    password = w.admin.set_password("jsmith", WHO)
    client = player_client(w)
    assert client.post("/api/player/login", json={"alias": "jsmith", "password": "nope"},
                       headers=H).status_code == 401
    assert client.post("/api/player/login", json={"alias": "jsmith", "password": password}
                       ).status_code == 403                       # no header: cross-site?
    r = client.post("/api/player/login", json={"alias": "jsmith", "password": password}, headers=H)
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    me = client.get("/api/me").json()["result"]
    assert me["flag_token"] == w.game.tokens.token("jsmith")
    public = client.get("/api/player/jsmith").json()["result"]
    assert "flag_token" not in json.dumps(public)
    for text in (client.get("/player/jsmith").text, json.dumps(public)):
        assert "Jsmith" not in text.replace("jsmith", "")          # real names never shown


def test_token_never_on_public_page(w: World) -> None:
    w.add_player("jsmith")
    client = player_client(w)
    html = client.get("/player/jsmith").text
    assert w.game.tokens.token("jsmith") not in html
    assert client.get("/api/me").status_code == 401


def test_login_rate_limit_and_brute_force_lab(w: World) -> None:
    w.add_player("jsmith")
    w.admin.set_password("jsmith", WHO)
    client = player_client(w)
    codes = [client.post("/api/player/login", json={"alias": "jsmith", "password": "x"},
                         headers=H).status_code for _ in range(11)]
    assert codes[-1] == 429
    w.c.params.values["limit_player_logins"] = False            # LAB: no limit
    assert client.post("/api/player/login", json={"alias": "jsmith", "password": "x"},
                       headers=H).status_code == 401


def test_link_wallet_with_a_signed_challenge(w: World) -> None:
    w.admin.add_player("jsmith", "J", "S", "", WHO)
    password = w.admin.set_password("jsmith", WHO)
    client = player_client(w)
    client.post("/api/player/login", json={"alias": "jsmith", "password": password}, headers=H)
    wallet = Player()
    c = client.post("/api/me/link-challenge", headers=H).json()["result"]
    bad = txmod.sign_message(Player().key, c["challenge"], c["chain_id"])
    r = client.post("/api/me/link", headers=H,
                    json={"challenge": c["challenge"], "pubkey": wallet.pubkey, "signature": bad})
    assert r.status_code == 400
    sig = txmod.sign_message(wallet.key, c["challenge"], c["chain_id"])
    r = client.post("/api/me/link", headers=H,
                    json={"challenge": c["challenge"], "pubkey": wallet.pubkey, "signature": sig})
    assert r.json()["result"]["address"] == wallet.address
    assert w.node.resolve("jsmith") == wallet.address
    again = client.post("/api/me/link", headers=H,
                        json={"challenge": c["challenge"], "pubkey": wallet.pubkey, "signature": sig})
    assert again.status_code == 400                          # challenges work once


def test_change_password(w: World) -> None:
    w.add_player("jsmith")
    password = w.admin.set_password("jsmith", WHO)
    client = player_client(w)
    client.post("/api/player/login", json={"alias": "jsmith", "password": password}, headers=H)
    assert client.post("/api/player/password", headers=H,
                       json={"old": password, "new": "short"}).status_code == 400
    assert client.post("/api/player/password", headers=H,
                       json={"old": password, "new": "a much better one"}).status_code == 200
    assert check_password("a much better one", w.game.roster()["jsmith"]["password_hash"])


def test_dashboard_shows_holders_and_takeovers(w: World) -> None:
    w.add_rig()
    w.add_player("jsmith")
    w.add_player("akoval")
    w.plant("pi01", ["jsmith"])
    w.plant("pi01", ["akoval"])
    data = w.node.dashboard()
    rig = [r for r in data["rigs"] if r["rig_id"] == "pi01"][0]
    assert rig["holders"][0]["alias"] == "akoval"
    assert data["feed"][0]["kind"] == "takeover"


# ---------- The whole loop against a real daemon, with a fake rig ----------

def test_full_game_loop_with_a_fake_rig(tmp_path: Path) -> None:
    import httpx
    from daemon_helpers import RIG_KEY, Daemon, wait_for
    from fake_rig import FakeRig

    d = Daemon(tmp_path)
    d.start()
    try:
        web_url = f"http://127.0.0.1:{d.web_port}"
        admin = httpx.Client(base_url=web_url, headers={
            "Authorization": "Bearer " + (d.data_dir / "admin_token").read_text().strip()})
        assert admin.post("/admin/api/players", json={"alias": "jsmith", "first": "J",
                                                       "last": "S"}).status_code == 200
        password = admin.post("/admin/api/players/jsmith/password").json()["result"]["password"]

        student = httpx.Client(base_url=web_url, headers=H)
        student.post("/api/player/login", json={"alias": "jsmith", "password": password})
        token = student.get("/api/me").json()["result"]["flag_token"]

        rig = FakeRig("127.0.0.1", d.port)
        rig.login("pi01.game", RIG_KEY)
        assert rig.report_flags({"jsmith": token})["result"] is True
        job = rig.mine_block()
        wait_for(lambda: student.get("/api/me").json()["result"]["collector"] > 0, 10, "payout")
        dash = student.get("/api/dashboard").json()
        holders = [r for r in dash["rigs"] if r["rig_id"] == "pi01"][0]["holders"]
        assert holders[0]["alias"] == "jsmith"

        # Link a wallet made with wallet.py, then collect with wallet.py.
        wallet_file = tmp_path / "w.json"
        run = [sys.executable, str(ROOT / "wallet" / "wallet.py"), "--wallet", str(wallet_file),
               "--server", web_url]
        subprocess.run(run + ["new"], capture_output=True, timeout=30)
        c = student.post("/api/me/link-challenge").json()["result"]
        out = subprocess.run(run + ["sign-message", c["challenge"]], capture_output=True,
                             text=True, timeout=30).stdout
        pub = out.split("Public key: ")[1].split()[0]
        sig = out.split("Signature:  ")[1].split()[0]
        assert student.post("/api/me/link", json={"challenge": c["challenge"], "pubkey": pub,
                                                  "signature": sig}).json()["ok"]
        out = subprocess.run(run + ["collect"], capture_output=True, text=True, timeout=30).stdout
        assert "Collected" in out, out
        # The job after a block was made before the collect tx arrived, so the collect
        # rides in the block after that (real pools refresh jobs every 30 s).
        job = rig.mine_block(job)
        job = rig.mine_block(job)
        address = student.get("/api/me").json()["result"]["address"]
        wait_for(lambda: student.get(f"/api/address/{address}").json()["balance"] > 0, 10,
                 "collected coins")
        rig.close()
    finally:
        d.stop()
