"""Difficulty retarget: every block, last 20 blocks, max 4x change."""
from __future__ import annotations

import chain
from chain import Header
from params import ParamSet

START = 1_000_000
MEDIUM_BITS = chain.target_to_bits(chain.MAX_TARGET // 2**20)


def headers(times: list[int], bits: int = MEDIUM_BITS) -> list[Header]:
    return [Header(1, bytes(32), bytes(32), t, bits, 0) for t in times]


def steady(count: int, gap: int) -> list[int]:
    return [START + i * gap for i in range(count)]


def target(bits: int) -> int:
    return chain.bits_to_target(bits)


def test_on_time_blocks_keep_difficulty() -> None:
    assert chain.next_bits(headers(steady(21, 60)), ParamSet()) == MEDIUM_BITS


def test_only_genesis_keeps_its_bits() -> None:
    assert chain.next_bits(headers([START]), ParamSet()) == MEDIUM_BITS


def test_fast_blocks_get_harder() -> None:
    new = chain.next_bits(headers(steady(21, 30)), ParamSet())
    ratio = target(MEDIUM_BITS) / target(new)
    assert 1.99 < ratio < 2.01


def test_slow_blocks_get_easier() -> None:
    new = chain.next_bits(headers(steady(21, 120)), ParamSet())
    ratio = target(new) / target(MEDIUM_BITS)
    assert 1.99 < ratio < 2.01


def test_change_is_clamped_to_4x() -> None:
    # Compare as bits: turning a target into bits drops its smallest digits.
    fast = chain.next_bits(headers(steady(21, 1)), ParamSet())
    assert fast == chain.target_to_bits(target(MEDIUM_BITS) // 4)
    slow = chain.next_bits(headers(steady(21, 6000)), ParamSet())
    assert slow == chain.target_to_bits(target(MEDIUM_BITS) * 4)


def test_window_is_last_20_blocks() -> None:
    # 30 old slow blocks, then 21 on-time blocks. Only the last 20 gaps count.
    times = steady(30, 600) + [START + 30 * 600 + i * 60 for i in range(21)]
    assert chain.next_bits(headers(times), ParamSet()) == MEDIUM_BITS


def test_short_history_uses_what_it_has() -> None:
    new = chain.next_bits(headers(steady(3, 30)), ParamSet())
    ratio = target(MEDIUM_BITS) / target(new)
    assert 1.99 < ratio < 2.01


def test_never_easier_than_max_target() -> None:
    new = chain.next_bits(headers(steady(21, 6000), chain.MAX_BITS), ParamSet())
    assert new == chain.MAX_BITS


def test_backwards_time_does_not_crash() -> None:
    times = steady(21, 60)
    times[-1] = times[0] - 10
    new = chain.next_bits(headers(times), ParamSet())
    assert new == chain.target_to_bits(target(MEDIUM_BITS) // 4)


def test_target_block_seconds_is_live() -> None:
    p = ParamSet()
    p.apply_changes({"target_block_seconds": 30}, 1, "x")
    assert chain.next_bits(headers(steady(21, 30)), p) == MEDIUM_BITS


def test_admin_override_ignores_clamp() -> None:
    p = ParamSet()
    p.apply_changes({"difficulty_override": 2**30}, 1, "x")
    new = chain.next_bits(headers(steady(21, 60)), p)
    assert new == chain.target_to_bits(chain.MAX_TARGET // 2**30)
