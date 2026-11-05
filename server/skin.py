"""Skins: what the resource is CALLED and how the site LOOKS.

The same server can be ClassCoin, Electricity, Water, Corn, Crude Oil or
Research Credits. A skin changes words and colors only. It NEVER changes
the protocol: signing prefixes, the block header, addresses and the Node
API stay the same on every server, so one wallet key works everywhere and
Rosenbank talks to every resource the same way. Each server is still its
own chain with its own chain id, so nothing signed for one resource can be
replayed on another.

A skin is a small TOML file in server/skins/. Pick it in config.toml:
  [skin]
  file = "/opt/classcoin/server/skins/electricity.toml"
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, fields
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKINS_DIR = HERE / "skins"
DEFAULT_SKIN = SKINS_DIR / "classcoin.toml"
COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
SYMBOL = re.compile(r"^[A-Z0-9]{2,6}$")
TEXT_MAX = 40


class SkinError(ValueError):
    """A skin file has a mistake."""


@dataclass(frozen=True)
class Skin:
    """Every word and color a skin can change. Plurals are written out (no grammar tricks)."""

    id: str = "classcoin"
    resource: str = "ClassCoin"        # the name of the thing, shown as the site name
    symbol: str = "CC"                 # short ticker, for the bank and exchanges
    unit: str = "coins"                # what amounts are counted in ("12.5 coins")
    produce: str = "mine"              # the verb: "mine", "generate", "harvest"...
    producing: str = "mining"          # "MINING IS PAUSED", "GENERATING IS PAUSED"
    rig: str = "rig"                   # one producer: "rig", "power plant", "well"
    rigs: str = "rigs"
    flag: str = "flag"                 # what players plant: "flag", "claim", "stake"
    flags: str = "flags"
    collector: str = "collector"       # where production waits: "collector", "silo"
    vault: str = "vault"               # where it is kept: "vault", "reservoir"
    emblem: str = "CC"                 # a few characters shown before the name
    tagline: str = "Classroom blockchain"
    accent: str = "#f5b301"            # main color (buttons, headings, banners)
    accent_text: str = "#000000"       # text color ON the accent color
    panel: str = "#1a2129"             # panel background (dark theme)
    background: str = "#0f1419"        # page background

    def words(self) -> dict[str, str]:
        """All fields, for templates and for the page's data- attributes."""
        return asdict(self)


def load_skin(path: Path) -> Skin:
    """Read and check a skin file. Missing fields keep the ClassCoin default."""
    if not path.exists():
        raise SkinError(f"no skin file at {path}")
    with open(path, "rb") as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as err:
            raise SkinError(f"{path}: {err}") from None
    section = data.get("skin", {})
    known = {field.name for field in fields(Skin)}
    values = {}
    for name, value in section.items():
        if name not in known:
            raise SkinError(f"{path}: unknown skin setting {name!r}")
        if not isinstance(value, str):
            raise SkinError(f"{path}: {name} must be text")
        values[name] = value.strip()
    skin = Skin(**values)
    check_skin(skin, path)
    return skin


def check_skin(skin: Skin, path: Path) -> None:
    """Colors must be #rrggbb, the symbol short capitals, the words short and printable."""
    for name in ("accent", "accent_text", "panel", "background"):
        if not COLOR.match(getattr(skin, name)):
            raise SkinError(f"{path}: {name} must look like #1a2b3c")
    if not SYMBOL.match(skin.symbol):
        raise SkinError(f"{path}: symbol must be 2-6 capital letters or digits, like ELEC")
    for name, value in skin.words().items():
        if value == "" or len(value) > TEXT_MAX or not value.isprintable():
            raise SkinError(f"{path}: {name} must be 1-{TEXT_MAX} printable characters")
        if "<" in value or ">" in value or '"' in value:
            raise SkinError(f"{path}: {name} may not contain < > or quotes")


def skin_css(skin: Skin) -> str:
    """The colors as CSS. Served at /skin.css, after style.css, so it wins."""
    return (":root {\n"
            f"  --accent: {skin.accent};\n"
            f"  --accent-text: {skin.accent_text};\n"
            f"  --panel: {skin.panel};\n"
            f"  --bg: {skin.background};\n"
            "}\n")


def available_skins() -> list[str]:
    return sorted(path.stem for path in SKINS_DIR.glob("*.toml"))
