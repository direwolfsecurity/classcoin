"""Live parameters: the rules the instructor can change while class runs.

Every parameter has a default, a type, limits, and a plain-English
description. The admin page shows the description.

How a change happens:
  1. The admin signs a governance transaction (see tx.py).
  2. A miner puts it in a block.
  3. The change starts with the NEXT block. Never before.

Coin amounts are stored in base units (1 coin = 100,000,000 base units).
We never use floats for money or rules, so every node gets the same answer.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

COIN = 100_000_000  # base units in one coin (same value as in tx.py)

# Parameter kinds.
INT = "int"            # a whole number
COINS = "coins"        # a whole number of base units, shown as coins
BOOL = "bool"          # true or false
CHOICE = "choice"      # one word from a fixed list
INT_LIST = "int_list"  # a list of whole numbers
COINS_LIST = "coins_list"  # a list of base-unit amounts


class ParamError(ValueError):
    """A parameter name or value is not allowed."""


@dataclass(frozen=True)
class Param:
    """One live parameter and its rules."""

    name: str
    kind: str
    default: Any
    description: str
    group: str
    min_value: int = 0
    max_value: int = 0
    choices: tuple[str, ...] = ()
    min_items: int = 0
    max_items: int = 0


@dataclass(frozen=True)
class ParamChange:
    """One change, saved so the admin page can show history."""

    height: int   # block that held the governance tx
    name: str
    old_value: Any
    new_value: Any
    txid: str


def _define() -> dict[str, Param]:
    """Build the table of every live parameter."""
    items = [
        # ---- Chain ----
        Param("target_block_seconds", INT, 60,
              "Seconds we want between blocks. Difficulty adjusts to hit this.",
              "chain", 1, 3600),
        Param("difficulty_override", INT, 0,
              "Force this difficulty for every block. 0 means automatic.",
              "chain", 0, 10**15),
        Param("block_reward", COINS, 50 * COIN,
              "New coins in each block (before halving).",
              "chain", 0, 1000 * COIN),
        Param("halving_interval", INT, 0,
              "Cut the block reward in half every this many blocks. 0 means never.",
              "chain", 0, 10_000_000),
        Param("min_fee", COINS, COIN // 100,
              "Smallest fee a transfer or burn may pay.",
              "chain", 0, 10 * COIN),
        # ---- Stratum (pool) ----
        Param("share_target_seconds", INT, 10,
              "Each miner should send about one share this often.",
              "stratum", 1, 120),
        Param("job_refresh_seconds", INT, 30,
              "Send miners a fresh job this often, even with no new block.",
              "stratum", 5, 600),
        Param("allow_personal_miners", BOOL, False,
              "Let a player mine with their own alias and keep the whole reward.",
              "stratum"),
        # ---- Security lab toggles (true = secure, the normal setting) ----
        Param("require_signatures", BOOL, True,
              "LAB: if false, the chain accepts transfers with no signature.",
              "lab"),
        Param("check_tx_nonce", BOOL, True,
              "LAB: if false, the same signed transfer can be replayed.",
              "lab"),
        Param("bind_shares_to_session", BOOL, True,
              "LAB: if false, a share can be stolen and sent from another session.",
              "lab"),
        Param("check_flag_tokens", BOOL, True,
              "LAB: if false, any flag file name counts, even fake ones.",
              "lab"),
        Param("require_rig_key", BOOL, True,
              "LAB: if false, anyone can log in as any rig.",
              "lab"),
        Param("limit_player_logins", BOOL, True,
              "LAB: if false, anyone can guess player passwords as fast as they like.",
              "lab"),
        # ---- Game ----
        Param("max_flags_per_rig", INT, 4,
              "Most flags that earn coins on one rig.",
              "game", 1, 20),
        Param("split_mode", CHOICE, "time_weighted",
              "How a rig's block reward is split between its flag holders.",
              "game", choices=("time_weighted", "ranked", "king")),
        Param("ranked_split", INT_LIST, [50, 30, 20],
              "Percent for each flag in ranked mode, oldest first. Must add to 100.",
              "game", 0, 100, min_items=1, max_items=20),
        Param("hold_cap_minutes", INT, 120,
              "In time_weighted mode, hold time stops counting after this many minutes.",
              "game", 1, 10_080),
        Param("baseline_income_per_block", COINS, COIN // 2,
              "Every player's collector gets this much each block.",
              "game", 0, 100 * COIN),
        Param("collector_cap", COINS, 500 * COIN,
              "Most a collector can hold before new income is lost.",
              "game", 0, 1_000_000 * COIN),
        Param("vault_capacity", COINS_LIST,
              [1000 * COIN, 2500 * COIN, 6000 * COIN, 15000 * COIN],
              "Vault size for each level (L1, L2, ...).",
              "game", 0, 10_000_000 * COIN, min_items=1, max_items=20),
        Param("vault_upgrade_cost", COINS_LIST,
              [0, 600 * COIN, 1800 * COIN, 5000 * COIN],
              "Price to reach each vault level. These coins are burned.",
              "game", 0, 10_000_000 * COIN, min_items=1, max_items=20),
        Param("shield_minutes", INT, 120,
              "After losing a flag, a player is protected for this many minutes.",
              "game", 0, 10_080),
        Param("new_player_shield_days", INT, 3,
              "New players are protected for this many days.",
              "game", 0, 60),
        Param("raid_cap_percent", INT, 20,
              "One takeover can remove at most this percent of a player's rig income.",
              "game", 1, 100),
        Param("temp_pause_c", INT, 75,
              "Miners pause at this temperature (Celsius). The Pi throttles at 80.",
              "game", 40, 79),
        Param("temp_resume_c", INT, 68,
              "Miners start again below this temperature (Celsius).",
              "game", 30, 78),
        Param("bounty_min", COINS, 1 * COIN,
              "Smallest bounty a player can post.",
              "game", 0, 1_000_000 * COIN),
        Param("bounty_max", COINS, 1000 * COIN,
              "Largest bounty a player can post.",
              "game", 0, 1_000_000 * COIN),
        Param("unclaimed_after_days", INT, 7,
              "Collector coins not collected for this many days go to CENTRAL_BANK.",
              "game", 1, 365),
        Param("bounty_refund_days", INT, 7,
              "Unclaimed player bounties go back to the poster after this many days.",
              "game", 1, 365),
    ]
    table: dict[str, Param] = {}
    for item in items:
        table[item.name] = item
    return table


PARAMS: dict[str, Param] = _define()


def default_values() -> dict[str, Any]:
    """Return a fresh dict of every parameter at its default value."""
    values: dict[str, Any] = {}
    for name, param in PARAMS.items():
        values[name] = _copy_value(param.default)
    return values


def _copy_value(value: Any) -> Any:
    """Copy lists so nobody changes a default by accident."""
    if isinstance(value, list):
        return list(value)
    return value


def _is_int(value: Any) -> bool:
    """True for real integers. In Python, True and False are ints too, so we reject them."""
    return isinstance(value, int) and not isinstance(value, bool)


def _check_number(param: Param, value: Any) -> None:
    """Check one whole number against the limits."""
    if not _is_int(value):
        raise ParamError(f"{param.name}: must be a whole number")
    if value < param.min_value or value > param.max_value:
        raise ParamError(
            f"{param.name}: must be between {param.min_value} and {param.max_value}"
        )


def _check_list(param: Param, value: Any) -> None:
    """Check a list of whole numbers."""
    if not isinstance(value, list):
        raise ParamError(f"{param.name}: must be a list")
    if len(value) < param.min_items or len(value) > param.max_items:
        raise ParamError(
            f"{param.name}: needs {param.min_items} to {param.max_items} items"
        )
    for item in value:
        _check_number(param, item)


def validate_value(name: str, value: Any) -> Any:
    """Check one value for one parameter. Return a safe copy, or raise ParamError."""
    param = PARAMS.get(name)
    if param is None:
        raise ParamError(f"unknown parameter: {name}")
    if param.kind in (INT, COINS):
        _check_number(param, value)
    elif param.kind == BOOL:
        if not isinstance(value, bool):
            raise ParamError(f"{name}: must be true or false")
    elif param.kind == CHOICE:
        if value not in param.choices:
            raise ParamError(f"{name}: must be one of {', '.join(param.choices)}")
    elif param.kind in (INT_LIST, COINS_LIST):
        _check_list(param, value)
    else:
        raise ParamError(f"{name}: unknown kind {param.kind}")
    return _copy_value(value)


def check_together(values: dict[str, Any]) -> None:
    """Rules that involve more than one parameter. Raise ParamError if broken."""
    if values["temp_resume_c"] >= values["temp_pause_c"]:
        raise ParamError("temp_resume_c must be lower than temp_pause_c")
    if sum(values["ranked_split"]) != 100:
        raise ParamError("ranked_split must add up to 100")
    if values["bounty_min"] > values["bounty_max"]:
        raise ParamError("bounty_min must not be bigger than bounty_max")
    capacity = values["vault_capacity"]
    cost = values["vault_upgrade_cost"]
    if len(capacity) != len(cost):
        raise ParamError("vault_capacity and vault_upgrade_cost need the same number of levels")
    for i in range(1, len(capacity)):
        if capacity[i] <= capacity[i - 1]:
            raise ParamError("each vault level must hold more than the one before")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse JSON like {"a": 1, "a": 2}. Which one wins would be unclear."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ParamError(f"parameter listed twice: {key}")
        result[key] = value
    return result


def parse_changes(memo: str) -> dict[str, Any]:
    """Read a governance memo: a JSON object like {"block_reward": 100, ...}.

    Each value is checked alone here. Rules that link two parameters
    are checked by ParamSet.check_changes().
    """
    try:
        data = json.loads(memo, object_pairs_hook=_no_duplicate_keys)
    except ValueError as err:
        if isinstance(err, ParamError):
            raise
        raise ParamError("governance memo is not valid JSON") from None
    if not isinstance(data, dict) or len(data) == 0:
        raise ParamError("governance memo must be a JSON object with at least one parameter")
    changes: dict[str, Any] = {}
    for name, value in data.items():
        changes[name] = validate_value(name, value)
    return changes


def changes_to_memo(changes: dict[str, Any]) -> str:
    """Write parameter changes as compact JSON for a governance memo."""
    return json.dumps(changes, sort_keys=True, separators=(",", ":"))


def _format_coins(units: int) -> str:
    """Base units as coins, like 150000000 -> '1.5' (same as tx.format_coins)."""
    whole = units // COIN
    part = units % COIN
    if part == 0:
        return str(whole)
    return f"{whole}." + str(part).rjust(8, "0").rstrip("0")


def _parse_coins(text: str) -> int:
    """'1.5' -> 150000000. No floats."""
    whole, _, part = text.strip().partition(".")
    if whole == "":
        whole = "0"
    if not whole.isdigit() or (part != "" and not part.isdigit()) or len(part) > 8:
        raise ParamError(f"not a coin amount: {text!r}")
    return int(whole) * COIN + int(part.ljust(8, "0") or "0")


def show_value(name: str, value: Any, unit: str = "coins") -> str:
    """A value the way people read it: amounts in the skin's unit, lists with commas."""
    kind = PARAMS[name].kind
    if kind == COINS:
        return _format_coins(value) + " " + unit
    if kind == COINS_LIST:
        return ", ".join(_format_coins(item) for item in value) + " " + unit
    if kind == INT_LIST:
        return ", ".join(str(item) for item in value)
    if kind == BOOL:
        return "true" if value else "false"
    return str(value)


def read_value(name: str, text: str) -> Any:
    """Turn what a person typed into a checked value.

    Coins are typed as coins ("100" or "0.5"), lists with commas
    ("1000, 2500"), true/false for yes/no settings.
    """
    if name not in PARAMS:
        raise ParamError(f"unknown parameter: {name}")
    kind = PARAMS[name].kind
    text = text.strip()
    value: Any
    if kind == INT:
        if not text.lstrip("-").isdigit():
            raise ParamError(f"{name} must be a whole number")
        value = int(text)
    elif kind == COINS:
        value = _parse_coins(text)
    elif kind == BOOL:
        if text.lower() not in ("true", "false", "on", "off", "yes", "no", "1", "0"):
            raise ParamError(f"{name} must be true or false")
        value = text.lower() in ("true", "on", "yes", "1")
    elif kind == CHOICE:
        value = text
    else:
        items = [item.strip() for item in text.split(",") if item.strip() != ""]
        if kind == COINS_LIST:
            value = [_parse_coins(item) for item in items]
        else:
            for item in items:
                if not item.isdigit():
                    raise ParamError(f"{name} must be whole numbers separated by commas")
            value = [int(item) for item in items]
    return validate_value(name, value)


@dataclass
class ParamSet:
    """The current value of every parameter, plus the history of changes."""

    values: dict[str, Any] = field(default_factory=default_values)
    history: list[ParamChange] = field(default_factory=list)

    def get(self, name: str) -> Any:
        """Read one parameter."""
        if name not in self.values:
            raise ParamError(f"unknown parameter: {name}")
        return self.values[name]

    def check_changes(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Check a group of changes without making them. Return safe values.

        Some parameters go together (like vault_capacity and
        vault_upgrade_cost). Change them in ONE governance transaction,
        because each one alone might break a rule.
        """
        trial = dict(self.values)
        safe: dict[str, Any] = {}
        for name, value in changes.items():
            safe[name] = validate_value(name, value)
            trial[name] = safe[name]
        check_together(trial)
        return safe

    def apply_changes(self, changes: dict[str, Any], height: int, txid: str) -> None:
        """Make changes and record them in the history.

        Call check_changes() first. The chain does this when it checks
        each governance transaction.
        """
        for name, value in changes.items():
            old = self.values[name]
            self.values[name] = _copy_value(value)
            self.history.append(ParamChange(height, name, old, _copy_value(value), txid))

    def copy(self) -> ParamSet:
        """Make an independent copy (used when we test a block)."""
        values: dict[str, Any] = {}
        for name, value in self.values.items():
            values[name] = _copy_value(value)
        return ParamSet(values, list(self.history))
