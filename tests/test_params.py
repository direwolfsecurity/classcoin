"""Live parameters: defaults, limits and cross-checks."""
from __future__ import annotations

import pytest

import params
from params import COIN, ParamError, ParamSet


def test_defaults_match_claude_md() -> None:
    p = ParamSet()
    assert p.get("target_block_seconds") == 60
    assert p.get("block_reward") == 50 * COIN
    assert p.get("max_flags_per_rig") == 4
    assert p.get("split_mode") == "time_weighted"
    assert p.get("hold_cap_minutes") == 120
    assert p.get("baseline_income_per_block") == COIN // 2
    assert p.get("collector_cap") == 500 * COIN
    assert p.get("vault_capacity") == [1000 * COIN, 2500 * COIN, 6000 * COIN, 15000 * COIN]
    assert p.get("vault_upgrade_cost") == [0, 600 * COIN, 1800 * COIN, 5000 * COIN]
    assert p.get("shield_minutes") == 120
    assert p.get("new_player_shield_days") == 3
    assert p.get("raid_cap_percent") == 20
    assert p.get("temp_pause_c") == 75
    assert p.get("temp_resume_c") == 68
    assert p.get("allow_personal_miners") is False


def test_lab_toggles_default_secure() -> None:
    p = ParamSet()
    for name in ("require_signatures", "check_tx_nonce", "bind_shares_to_session",
                 "check_flag_tokens", "require_rig_key"):
        assert p.get(name) is True


def test_every_param_has_a_description_and_valid_default() -> None:
    for name, param in params.PARAMS.items():
        assert param.description
        params.validate_value(name, param.default)
    params.check_together(params.default_values())


def test_defaults_are_not_shared() -> None:
    a = ParamSet()
    a.values["ranked_split"].append(5)
    assert ParamSet().get("ranked_split") == [50, 30, 20]


@pytest.mark.parametrize("name, value", [
    ("nope", 1),
    ("target_block_seconds", 0),
    ("target_block_seconds", 3601),
    ("target_block_seconds", 1.5),
    ("target_block_seconds", True),
    ("require_signatures", 1),
    ("split_mode", "random"),
    ("ranked_split", [50, "30"]),
    ("ranked_split", []),
    ("temp_pause_c", 80),
])
def test_bad_values_rejected(name: str, value: object) -> None:
    with pytest.raises(ParamError):
        params.validate_value(name, value)


def test_cross_checks() -> None:
    p = ParamSet()
    with pytest.raises(ParamError):
        p.check_changes({"temp_resume_c": 75})
    with pytest.raises(ParamError):
        p.check_changes({"ranked_split": [50, 30]})
    with pytest.raises(ParamError):
        p.check_changes({"vault_capacity": [1000 * COIN, 900 * COIN, 6000 * COIN, 15000 * COIN]})
    with pytest.raises(ParamError):
        p.check_changes({"vault_capacity": [1000 * COIN]})
    # Together the two lists are fine.
    p.check_changes({"vault_capacity": [1000 * COIN], "vault_upgrade_cost": [0]})


def test_set_records_history() -> None:
    p = ParamSet()
    p.apply_changes({"block_reward": 100 * COIN}, 7, "abc")
    assert p.get("block_reward") == 100 * COIN
    change = p.history[-1]
    assert (change.height, change.name, change.old_value, change.new_value) == (
        7, "block_reward", 50 * COIN, 100 * COIN)


def test_copy_is_independent() -> None:
    p = ParamSet()
    q = p.copy()
    q.apply_changes({"require_signatures": False}, 1, "x")
    assert p.get("require_signatures") is True
    assert p.history == []


def test_memo_round_trip() -> None:
    changes = {"vault_capacity": [1000 * COIN, 2500 * COIN, 6000 * COIN, 15000 * COIN],
               "require_signatures": False}
    memo = params.changes_to_memo(changes)
    assert params.parse_changes(memo) == changes


@pytest.mark.parametrize("memo", ["not json", "5", "[]", "{}", '{"nope": 1}',
                                  '{"require_signatures": 1}',
                                  '{"check_tx_nonce": true, "check_tx_nonce": false}',
                                  '{"paused": true}'])
def test_bad_memos(memo: str) -> None:
    with pytest.raises(ParamError):
        params.parse_changes(memo)
