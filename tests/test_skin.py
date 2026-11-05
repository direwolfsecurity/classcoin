"""Skins: the same server as Electricity, Water, Corn... Words and colors only."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db as dbmod
import playerweb
import skin as skinmod
import tx as txmod
import web
from admin import Admin, Who
from game.economy import Game
from helpers import SYSTEM, Player, mine, new_chain
from node import Node
from stratum import StratumServer

WHO = Who("test", "127.0.0.1")
BUILT_IN = ["classcoin", "corn", "electricity", "oil", "research", "water"]


def test_all_built_in_skins_load() -> None:
    assert skinmod.available_skins() == BUILT_IN
    symbols = set()
    for name in BUILT_IN:
        s = skinmod.load_skin(skinmod.SKINS_DIR / f"{name}.toml")
        assert s.id == name
        symbols.add(s.symbol)
    assert len(symbols) == len(BUILT_IN)          # every resource has its own ticker


@pytest.mark.parametrize("line, problem", [
    ('accent = "red"', "accent"),
    ('symbol = "water"', "symbol"),
    ('unit = "<b>"', "unit"),
    ('nope = "x"', "unknown"),
    ('unit = ""', "unit"),
    ('rb_reference_cents = "10"', "whole number"),
    ('rb_reference_cents = 0', "rb_reference_cents"),
])
def test_bad_skins(tmp_path: Path, line: str, problem: str) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(f"[skin]\n{line}\n")
    with pytest.raises(skinmod.SkinError, match=problem):
        skinmod.load_skin(path)


def test_missing_fields_keep_the_default(tmp_path: Path) -> None:
    path = tmp_path / "small.toml"
    path.write_text('[skin]\nresource = "Steel"\nsymbol = "STL"\nunit = "tons"\n')
    s = skinmod.load_skin(path)
    assert (s.resource, s.unit, s.rig) == ("Steel", "tons", "rig")


@pytest.fixture
def water(tmp_path: Path):
    """A whole node dressed as the Water server."""
    admin_player = Player()
    c = new_chain(admin_player)
    database = dbmod.Database(tmp_path / "chain.db")
    dbmod.start_chain(database, c.block_at(0))
    s = skinmod.load_skin(skinmod.SKINS_DIR / "water.toml")
    node = Node(c, database, skin=s)
    node.pool = StratumServer(c, database, {}, 1, 4096)
    keys = {"admin": txmod.private_key_to_hex(admin_player.key)}
    for name, player in SYSTEM.items():
        keys[name] = txmod.private_key_to_hex(player.key)
    admin = Admin(node, keys, tmp_path, 1)
    game = Game(node, keys)
    node.game = game
    app = web.make_web_app(node)
    playerweb.install(app, game)
    return node, admin, TestClient(app)


def visible_text(html: str) -> str:
    """The words a person sees: no tags, no attributes, no scripts."""
    html = re.sub(r"<script.*?</script>", " ", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)


def test_student_pages_use_the_skin_words(water) -> None:
    node, admin, client = water
    alice = Player()
    admin.add_player("jsmith", "J", "S", alice.address, WHO)
    mine(node.chain, alice.address)
    t = txmod.make_transfer(alice.key, Player().address, txmod.COIN, txmod.COIN // 100, 0,
                            node.chain.chain_id)
    node.submit_tx(t.to_dict())
    mine(node.chain, Player().address, node.mempool.txs())
    pages = ["/", "/blocks", "/block/1", f"/tx/{t.txid()}", f"/address/{alice.address}",
             "/mempool", "/wallet", "/player/jsmith", "/login"]
    for path in pages:
        text = visible_text(client.get(path).text)
        assert "Water" in text, path
        assert not re.search(r"\bcoins?\b", text, re.I), (path, "says coin")
        assert "ClassCoin" not in text, path
    assert "gallons" in visible_text(client.get(f"/address/{alice.address}").text)
    assert "Wells" in client.get("/").text


def test_skin_reaches_the_scripts_and_the_colors(water) -> None:
    node, admin, client = water
    html = client.get("/").text
    assert 'data-unit="gallons"' in html and 'data-rig="well"' in html
    css = client.get("/skin.css")
    assert css.headers["content-type"].startswith("text/css")
    assert "--accent: #38bdf8" in css.text
    assert '<link rel="stylesheet" href="/skin.css">' in html


def test_apis_tell_what_the_resource_is(water) -> None:
    node, admin, client = water
    info = client.get("/api/info").json()
    assert (info["resource"], info["symbol"], info["unit"]) == ("Water", "H2O", "gallons")
    assert info["rb_reference_cents"] == 20
    assert client.get("/api/skin").json()["vault"] == "reservoir"


def test_announcements_use_the_unit(water) -> None:
    node, admin, client = water
    queue = node.feed.subscribe()
    admin.set_params({"block_reward": "75"}, WHO)
    mine(node.chain, Player().address, node.mempool.txs())
    node.block_added(node.chain.tip.block, "tip")
    admin.set_paused(True, WHO)
    texts = [data["text"] for name, data in
             [queue.get_nowait() for _ in range(queue.qsize())] if name == "announce"]
    assert "RULE CHANGE: block_reward = 75 gallons" in texts
    assert "PUMPING PAUSED" in texts


def test_protocol_is_the_same_under_every_skin(water) -> None:
    """A skin must never change what gets signed: one key works on every resource."""
    node, admin, client = water
    v = client.get("/api/wallet-selftest").json()
    key = txmod.private_key_from_hex(v["seed"])
    assert txmod.sign_message(key, v["message"], v["chain_id"]) == v["message_signature"]
    assert txmod.TX_DOMAIN == b"classcoin:"
    assert txmod.MESSAGE_DOMAIN == b"ClassCoin Signed Message\n"


def test_one_key_same_address_separate_chains() -> None:
    """Same key on two resources: same address, separate balances, no cross-chain replay."""
    p = Player()
    water_chain = new_chain(Player())
    oil_chain = new_chain(Player())
    mine(water_chain, p.address)
    mine(oil_chain, p.address)
    t = txmod.make_transfer(p.key, Player().address, txmod.COIN, txmod.COIN // 100, 0,
                            water_chain.chain_id)
    assert txmod.signature_ok(t, water_chain.chain_id)
    assert not txmod.signature_ok(t, oil_chain.chain_id)     # can't be replayed on Oil


def test_daemon_starts_with_a_skin(tmp_path: Path) -> None:
    import httpx
    from daemon_helpers import Daemon

    d = Daemon(tmp_path)
    d.extra_args = ["--skin", str(skinmod.SKINS_DIR / "corn.toml")]
    d.start()
    try:
        assert "Skin: Corn (CORN, counted in bushels)" in d.log()
        assert httpx.get(f"http://127.0.0.1:{d.web_port}/api/info").json()["unit"] == "bushels"
    finally:
        d.stop()
