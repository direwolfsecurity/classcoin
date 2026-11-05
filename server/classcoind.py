"""classcoind: the ClassCoin server. One process, one event loop.

Phase 2 runs the node (chain + database) and the stratum pool.
The web site comes in Phase 3.

Run it:
  /opt/classcoin/venv/bin/python /opt/classcoin/server/classcoind.py
Reload rigs.toml without a restart:
  sudo systemctl reload classcoind     (sends SIGHUP)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
import tomllib
from pathlib import Path

import chain
import db as dbmod
import stratum
import tx as txmod
from chain import Block, Chain
from stratum import Session, StratumServer

log = logging.getLogger("classcoind")
HERE = Path(__file__).resolve().parent
KEYS_FILE = "server_keys.json"
KEY_NAMES = ("admin",) + chain.SYSTEM_NAMES


# ---------- Settings ----------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClassCoin node and mining pool")
    parser.add_argument("--config", default=str(HERE / "config.toml"),
                        help="boot-time settings file")
    parser.add_argument("--data-dir", help="where chain.db and keys live")
    parser.add_argument("--rigs", help="rigs.toml file")
    parser.add_argument("--stratum-host", help="address to listen on")
    parser.add_argument("--stratum-port", type=int, help="stratum TCP port")
    parser.add_argument("--genesis-difficulty", type=int,
                        help="difficulty for a NEW chain only (1 = easiest)")
    return parser.parse_args(argv)


def load_settings(args: argparse.Namespace) -> dict:
    """Read config.toml, then let command-line options win."""
    with open(args.config, "rb") as f:
        config = tomllib.load(f)
    server = config.get("server", {})
    settings = {
        "coin_name": config.get("coin", {}).get("name", "ClassCoin"),
        "data_dir": Path(args.data_dir or server.get("data_dir", "/opt/classcoin/data")),
        "rigs_file": Path(args.rigs or server.get("rigs_file", str(HERE / "rigs.toml"))),
        "stratum_host": args.stratum_host or server.get("stratum_host", "0.0.0.0"),
        "stratum_port": args.stratum_port or server.get("stratum_port", 3333),
        "genesis_difficulty": args.genesis_difficulty
        or config.get("new_chain", {}).get("genesis_difficulty", 2**24),
        "start_share_difficulty": config.get("stratum", {}).get("start_share_difficulty", 65536),
        "max_line_bytes": config.get("stratum", {}).get("max_line_bytes", 16384),
    }
    return settings


# ---------- Server keys ----------

def load_or_make_keys(data_dir: Path) -> dict[str, str]:
    """Load the server's private keys (hex), or make them the first time.

    admin signs parameter changes. MINE_ESCROW, CENTRAL_BANK and BOUNTY_ESCROW
    hold game money. This file is secret: only the classcoin user may read it.
    """
    path = data_dir / KEYS_FILE
    if path.exists():
        with open(path) as f:
            keys = json.load(f)
        for name in KEY_NAMES:
            if name not in keys:
                raise RuntimeError(f"{path} is missing the {name} key")
        return keys
    keys = {}
    for name in KEY_NAMES:
        keys[name] = txmod.private_key_to_hex(txmod.new_private_key())
    data_dir.mkdir(parents=True, exist_ok=True)
    # Create the file so only the owner can read it, BEFORE writing secrets.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(keys, f, indent=2)
    log.info("Made new server keys in %s", path)
    return keys


def address_of(key_hex: str) -> str:
    return txmod.address_from_pubkey(txmod.pubkey_hex(txmod.private_key_from_hex(key_hex)))


# ---------- The chain ----------

def open_chain(database: dbmod.Database, keys: dict[str, str], genesis_difficulty: int) -> Chain:
    """Load the saved chain, or start a new one if there is none."""
    the_chain = dbmod.load_chain(database)
    if the_chain is not None:
        if the_chain.admin_address != address_of(keys["admin"]):
            log.warning("WARNING: server_keys.json does not match this chain's admin.")
        return the_chain
    system = {}
    for name in chain.SYSTEM_NAMES:
        system[name] = address_of(keys[name])
    target = max(1, chain.MAX_TARGET // max(1, genesis_difficulty))
    genesis = chain.make_genesis(chain.new_chain_id(), address_of(keys["admin"]),
                                 system, int(time.time()), chain.target_to_bits(target))
    log.info("No chain found. Started a NEW chain.")
    return dbmod.start_chain(database, genesis)


def friendly(number: float) -> str:
    """Show a number with commas, like 12,345."""
    if number >= 100:
        return f"{number:,.0f}"
    return f"{number:,.2f}"


def make_block_logger(the_chain: Chain, pool: StratumServer):
    """Return a function that prints each new block in plain English."""

    def on_block(block: Block, how: str, session: Session) -> None:
        coinbase = block.txs[0]
        entry = the_chain.get(block.hash_hex())
        height = entry.height if entry else "?"
        paid_to = coinbase.to
        for name, address in the_chain.system_addresses.items():
            if address == coinbase.to:
                paid_to = name
        next_difficulty = chain.difficulty(the_chain.next_bits())
        message = (f"Block {height} found by {session.name()}. "
                   f"{txmod.format_coins(coinbase.amount)} coins went to {paid_to}. "
                   f"Next difficulty {friendly(next_difficulty)}. "
                   f"Rigs online: {', '.join(pool.connected_rigs()) or 'none'}.")
        if how == chain.REORG:
            message += " (This switched the chain to a branch with more work.)"
        if how == chain.SIDE:
            message = f"Side-branch block at height {height} from {session.name()}."
        log.info(message)

    return on_block


# ---------- Run ----------

async def run(settings: dict) -> None:
    database = dbmod.Database(settings["data_dir"] / "chain.db")
    keys = load_or_make_keys(settings["data_dir"])
    the_chain = open_chain(database, keys, settings["genesis_difficulty"])
    rigs = stratum.load_rigs(settings["rigs_file"])
    pool = StratumServer(the_chain, database, rigs, settings["start_share_difficulty"],
                         settings["max_line_bytes"])
    pool.on_block = make_block_logger(the_chain, pool)
    await pool.start(settings["stratum_host"], settings["stratum_port"])
    log.info("%s node ready. Chain %s, height %d, difficulty %s.",
             settings["coin_name"], the_chain.chain_id, the_chain.height,
             friendly(chain.difficulty(the_chain.next_bits())))
    log.info("Stratum listening on %s:%d. Rigs registered: %s.",
             settings["stratum_host"], pool.port(), ", ".join(sorted(rigs)) or "none")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.add_signal_handler(signal.SIGINT, stop.set)
    loop.add_signal_handler(signal.SIGHUP, lambda: reload_rigs(pool, settings["rigs_file"]))
    await stop.wait()
    log.info("Stopping.")
    await pool.stop()
    database.close()


def reload_rigs(pool: StratumServer, path: Path) -> None:
    """SIGHUP: read rigs.toml again. A broken file keeps the old list."""
    try:
        rigs = stratum.load_rigs(path)
    except stratum.RigFileError as err:
        log.error("rigs.toml has a mistake, keeping the old rig list: %s", err)
        return
    pool.set_rigs(rigs)
    log.info("Reloaded rigs: %s", ", ".join(sorted(rigs)) or "none")


def main() -> None:
    logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    settings = load_settings(parse_args())
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
