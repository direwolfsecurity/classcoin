"""Phase 6c: shields, new-player protection, and the raid cap."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from test_game import WHO, World
from tx import COIN


@pytest.fixture
def w(tmp_path: Path) -> World:
    world = World(tmp_path)
    world.add_rig("pi01")
    world.add_rig("pi02")
    for alias in ("jsmith", "akoval"):
        world.add_player(alias)
    return world


def make_old(w: World, alias: str, days: int) -> None:
    """Pretend the player's account was made some days ago."""
    w.db.conn.execute("UPDATE players SET created_at = created_at - ? WHERE alias = ?",
                      (days * 86400, alias))
    w.db.conn.commit()


def end_shield(w: World, alias: str) -> None:
    w.game.store.set_shield(alias, int(time.time()) - 1)


def give_income(w: World, alias: str, amounts: dict[str, int]) -> None:
    """Recent rig income (what the raid cap looks at)."""
    for rig_id, amount in amounts.items():
        w.game.store.add_event("payout", rig_id, alias, "", amount)


def flags(w: World, rig_id: str) -> set[str]:
    return set(w.game.store.flags(rig_id))


# ---------- New players ----------

def test_new_players_are_protected(w: World) -> None:
    w.c.params.values["new_player_shield_days"] = 3
    w.plant("pi01", ["jsmith"])
    w.plant("pi01", ["akoval"])
    assert flags(w, "pi01") == {"jsmith", "akoval"}       # jsmith is new: the flag stays
    make_old(w, "jsmith", 4)
    w.plant("pi01", ["akoval"])
    assert flags(w, "pi01") == {"akoval"}                 # 4 days old: fair game


def test_new_player_protection_counts_from_the_account_not_the_season(w: World) -> None:
    w.c.params.values["new_player_shield_days"] = 3
    make_old(w, "jsmith", 10)
    w.admin.reset("RESET", WHO)                            # a new season...
    w.c.params.values["new_player_shield_days"] = 3
    assert not w.game.is_shielded("jsmith", int(time.time()))   # ...is not a new player


# ---------- Shields after a takeover ----------

def test_losing_a_flag_shields_your_other_flags(w: World) -> None:
    w.plant("pi01", ["jsmith"])
    w.plant("pi02", ["jsmith"])
    w.plant("pi01", ["akoval"])                            # takeover on pi01
    assert flags(w, "pi01") == {"akoval"}
    assert w.game.is_shielded("jsmith", int(time.time()))
    w.plant("pi02", ["akoval"])                            # try again on pi02...
    assert "jsmith" in flags(w, "pi02")                    # ...the shield holds
    end_shield(w, "jsmith")
    w.plant("pi02", ["akoval"])
    assert flags(w, "pi02") == {"akoval"}                  # shield over: takeover works


def test_shield_minutes_zero_means_no_protection(w: World) -> None:
    w.c.params.values["shield_minutes"] = 0
    give_income(w, "jsmith", {"pi01": 100 * COIN})
    w.plant("pi01", ["jsmith"])
    w.plant("pi02", ["jsmith"])
    w.plant("pi01", ["akoval"])
    assert flags(w, "pi01") == {"akoval"}                  # no raid cap without shields
    w.plant("pi02", ["akoval"])
    assert flags(w, "pi02") == {"akoval"}


def test_takeover_announcement_says_shield(w: World) -> None:
    queue = w.node.feed.subscribe()
    w.plant("pi01", ["jsmith"])
    w.plant("pi01", ["akoval"])
    texts = [data["text"] for name, data in
             [queue.get_nowait() for _ in range(queue.qsize())] if name == "announce"]
    assert any("AKOVAL KNOCKED JSMITH OFF PI01" in t and "shielded until" in t for t in texts)


# ---------- The raid cap ----------

def test_raid_cap_keeps_a_big_flag_earning_until_the_shield_ends(w: World) -> None:
    give_income(w, "jsmith", {"pi01": 90 * COIN, "pi02": 10 * COIN})   # pi01 = 90% of income
    w.plant("pi01", ["jsmith"])
    w.plant("pi01", ["akoval"])
    rows = w.game.store.flag_rows("pi01")
    assert "jsmith" in rows and rows["jsmith"]["drop_after"] > 0        # still there...
    feed = w.game.feed_view()
    assert feed[0]["kind"] == "takeover" and "raid cap" in feed[0]["detail"]
    w.c.params.values["baseline_income_per_block"] = 0
    w.rig_block("pi01")
    assert w.collector("jsmith") > 0                                    # ...and still earning
    # Time passes: the raid cap ends, and the flag drops quietly.
    w.game.store.set_drop_after("pi01", "jsmith", int(time.time()) - 1)
    w.plant("pi01", ["akoval"])
    assert flags(w, "pi01") == {"akoval"}
    assert w.game.feed_view()[0]["detail"] == "raid cap time is over"


def test_small_losses_are_not_capped(w: World) -> None:
    w.c.params.values["raid_cap_percent"] = 20
    give_income(w, "jsmith", {"pi01": 20 * COIN, "pi02": 80 * COIN})   # exactly 20%: not over
    w.plant("pi01", ["jsmith"])
    w.plant("pi01", ["akoval"])
    assert flags(w, "pi01") == {"akoval"}


def test_putting_a_raided_flag_back_makes_it_yours_again(w: World) -> None:
    give_income(w, "jsmith", {"pi01": 100 * COIN})
    w.plant("pi01", ["jsmith"])
    w.plant("pi01", ["akoval"])
    assert w.game.store.flag_rows("pi01")["jsmith"]["drop_after"] > 0
    w.plant("pi01", ["akoval", "jsmith"])                     # jsmith fixed the file in time
    assert w.game.store.flag_rows("pi01")["jsmith"]["drop_after"] == 0


def test_raid_capped_flag_keeps_its_place_in_line(w: World) -> None:
    """The defender's flag is older, so it keeps its counted slot while capped."""
    w.c.params.values["max_flags_per_rig"] = 1
    give_income(w, "jsmith", {"pi01": 100 * COIN})
    w.plant("pi01", ["jsmith"], since_ago=600)
    w.plant("pi01", ["akoval"])
    holders = w.game.holders_view()["pi01"]
    assert holders[0]["alias"] == "jsmith" and holders[0]["counted"]
    assert holders[0]["raided_until"] > 0
    assert holders[1]["alias"] == "akoval" and not holders[1]["counted"]


# ---------- Admin and views ----------

def test_admin_shield(w: World) -> None:
    until = w.admin.set_shield("akoval", 30, WHO)
    assert until > time.time() + 29 * 60 and w.game.is_shielded("akoval", int(time.time()))
    w.admin.set_shield("akoval", 0, WHO)
    assert not w.game.is_shielded("akoval", int(time.time()))
    players = {p["alias"]: p for p in w.admin.players_view()}
    assert "password_hash" not in players["akoval"]
    with pytest.raises(Exception):
        w.admin.set_shield("nobody", 10, WHO)


def test_views_show_shields(w: World) -> None:
    w.plant("pi01", ["jsmith"])
    w.admin.set_shield("jsmith", 60, WHO)
    holders = w.game.holders_view()["pi01"]
    assert holders[0]["shielded"] is True
    assert w.game.player_public("jsmith")["shield_until"] > time.time()
