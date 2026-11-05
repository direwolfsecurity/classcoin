"""Rigs and flags: King of the Hill.

Hold time is tracked by the SERVER. The first time we see a valid flag on
a rig is its start time. If a report comes in without that flag, the flag
is gone and its timer is over. File times on the Pi are ignored (students
can fake them with `touch -d`).

Every block a rig finds pays MINE_ESCROW. The game splits that reward
between the rig's counted flag holders. All math is whole numbers.
"""
from __future__ import annotations

from dataclasses import dataclass

TIME_WEIGHTED = "time_weighted"
RANKED = "ranked"
KING = "king"


@dataclass(frozen=True)
class Holder:
    alias: str
    since: int      # unix time the server first saw the flag


def changes(current: dict[str, int], reported: list[str]) -> tuple[list[str], list[str]]:
    """Which flags are new on the rig, and which are gone."""
    gained = []
    for alias in reported:
        if alias not in current and alias not in gained:
            gained.append(alias)
    lost = []
    for alias in sorted(current):
        if alias not in reported:
            lost.append(alias)
    return gained, lost


def counted_holders(flags: dict[str, int], max_flags: int) -> list[Holder]:
    """The flags that earn coins: the oldest max_flags of them, oldest first."""
    holders = []
    for alias, since in flags.items():
        holders.append(Holder(alias, since))
    holders.sort(key=lambda holder: (holder.since, holder.alias))
    return holders[:max_flags]


def minutes_held(holder: Holder, now: int) -> int:
    return max(0, now - holder.since) // 60


def weights(holders: list[Holder], mode: str, now: int, hold_cap_minutes: int,
            ranked_split: list[int]) -> list[int]:
    """How much each holder's share weighs, in the same order as holders."""
    result = []
    for place, holder in enumerate(holders):
        if mode == KING:
            result.append(100 if place == 0 else 0)
        elif mode == RANKED:
            result.append(ranked_split[place] if place < len(ranked_split) else 0)
        else:
            # time_weighted: minutes held, capped. Everyone counts at least 1 minute.
            result.append(max(1, min(minutes_held(holder, now), hold_cap_minutes)))
    return result


def split(amount: int, holders: list[Holder], holder_weights: list[int]) -> dict[str, int]:
    """Split a whole number of coins by weight. Shares always add up to `amount`.

    Rounding leftovers (a few base units) go to the oldest holder.
    """
    if not holders:
        return {}
    total_weight = sum(holder_weights)
    shares: dict[str, int] = {}
    if total_weight == 0:
        shares[holders[0].alias] = amount
        return shares
    given = 0
    for holder, weight in zip(holders, holder_weights):
        share = amount * weight // total_weight
        shares[holder.alias] = share
        given += share
    shares[holders[0].alias] += amount - given
    return shares
