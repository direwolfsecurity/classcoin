"""db.py (save and replay) and rigs.toml loading."""
from __future__ import annotations

from pathlib import Path

import pytest

import chain
import db as dbmod
import stratum
import tx as txmod
from helpers import Player, mine, new_chain, solve
from tx import COIN


def save_all(c: chain.Chain, database: dbmod.Database) -> None:
    for entry in c.entries.values():
        database.save_block(entry.block, entry.height)


def test_empty_db_has_no_chain(tmp_path: Path) -> None:
    assert dbmod.load_chain(dbmod.Database(tmp_path / "chain.db")) is None


def test_save_and_replay(tmp_path: Path) -> None:
    admin, alice, bob = Player(), Player(), Player()
    c = new_chain(admin)
    database = dbmod.Database(tmp_path / "chain.db")
    dbmod.start_chain(database, c.block_at(0))
    mine(c, alice.address)
    t = txmod.make_transfer(alice.key, bob.address, 3 * COIN, COIN // 100, 0, c.chain_id)
    mine(c, alice.address, [t])
    # A side-branch block is saved too, and replays as a side block.
    side_coinbase = txmod.make_coinbase(bob.address, 50 * COIN, 1, "side")
    side = solve(chain.Block(chain.Header(
        1, bytes.fromhex(c.genesis_hash), chain.compute_merkle([side_coinbase]),
        c.block_at(1).header.timestamp + 1, chain.MAX_BITS, 0), (side_coinbase,)))
    c.add_block(side, now=side.header.timestamp)
    save_all(c, database)
    database.close()

    again = dbmod.load_chain(dbmod.Database(tmp_path / "chain.db"))
    assert again is not None
    assert again.tip.hash == c.tip.hash
    assert again.ledger.balances == c.ledger.balances
    assert again.get(side.hash_hex()) is not None


def test_chain_id_mismatch_is_refused(tmp_path: Path) -> None:
    database = dbmod.Database(tmp_path / "chain.db")
    dbmod.start_chain(database, new_chain(Player()).block_at(0))
    database.set_meta("chain_id", "0" * 16)
    with pytest.raises(RuntimeError):
        dbmod.load_chain(database)


def test_wal_mode(tmp_path: Path) -> None:
    database = dbmod.Database(tmp_path / "chain.db")
    mode = database.conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"


def test_rig_reports(tmp_path: Path) -> None:
    database = dbmod.Database(tmp_path / "chain.db")
    database.save_rig_flags("pi01", [{"name": "a", "token": "b"}])
    database.save_rig_status("pi01", {"temp_c": 50})
    report = database.rig_report("pi01")
    assert report["flags"] == [{"name": "a", "token": "b"}]
    assert report["status"] == {"temp_c": 50}


# ---------- rigs.toml ----------

def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "rigs.toml"
    path.write_text(text)
    return path


def test_load_rigs(tmp_path: Path) -> None:
    path = write(tmp_path, """
[rigs.pi01]
key = "0123456789abcdef"
[rigs.pi-train]
key = "0123456789abcdef"
class = "city"
city_system = "DCC train control"
temp_pause_c = 70
""")
    rigs = stratum.load_rigs(path)
    assert rigs["pi01"].rig_class == "dedicated"
    assert rigs["pi-train"].city_system == "DCC train control"
    assert rigs["pi-train"].temp_pause_c == 70


def test_example_rigs_file_loads() -> None:
    example = Path(__file__).resolve().parent.parent / "server" / "rigs.example.toml"
    assert set(stratum.load_rigs(example)) == {"pi01", "pi02"}


def test_missing_rigs_file_means_no_rigs(tmp_path: Path) -> None:
    assert stratum.load_rigs(tmp_path / "nope.toml") == {}


@pytest.mark.parametrize("text", [
    '[rigs.PI01]\nkey = "0123456789abcdef"',
    '[rigs.pi01]\nkey = "short"',
    '[rigs.pi01]\nkey = "0123456789abcdef"\nclass = "laptop"',
    '[rigs.pi01]\nkey = "0123456789abcdef"\ntemp_pause_c = 85',
    '[rigs.pi01]\nkey = "0123456789abcdef"\nworkers = "all"',
    'this is not toml ][',
])
def test_bad_rigs_files(tmp_path: Path, text: str) -> None:
    with pytest.raises(stratum.RigFileError):
        stratum.load_rigs(write(tmp_path, text))
