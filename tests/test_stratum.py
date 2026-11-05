"""Stratum-lite against a real classcoind over a real socket."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from daemon_helpers import CITY_KEY, MINER, RIG_KEY, Daemon, wait_for
from fake_miner import FakeMiner

ERR_JOB_NOT_FOUND = 21
ERR_DUPLICATE = 22
ERR_LOW_DIFFICULTY = 23
ERR_UNAUTHORIZED = 24
ERR_NOT_SUBSCRIBED = 25


@pytest.fixture(scope="module")
def daemon(tmp_path_factory: pytest.TempPathFactory):
    d = Daemon(tmp_path_factory.mktemp("node"))
    d.start()
    yield d
    d.stop()


@pytest.fixture
def rig(daemon: Daemon):
    m = FakeMiner("127.0.0.1", daemon.port)
    reply = m.login("pi01.test", RIG_KEY)
    assert reply["result"] is True
    yield m
    m.close()


def error_code(reply: dict) -> int:
    assert reply["result"] is not True
    return reply["error"][0]


# ---------- The big one: the real Pi miner mines real blocks ----------

def test_miner_py_mines_five_blocks_and_restart_replays(tmp_path: Path) -> None:
    d = Daemon(tmp_path)
    d.start()
    try:
        check_real_miner_and_restart(d, tmp_path)
    finally:
        d.stop()   # always, even if a check fails, so no daemon is left running


def check_real_miner_and_restart(d: Daemon, tmp_path: Path) -> None:
    flags = tmp_path / "flags"
    flags.mkdir()
    (flags / "jsmith").write_text("token-for-jsmith\n")
    miner = subprocess.Popen(
        [sys.executable, str(MINER), "--pool", f"127.0.0.1:{d.port}", "--rig", "pi01",
         "--key", RIG_KEY, "--worker", "itest", "--flags-dir", str(flags)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        wait_for(lambda: d.height() >= 5, 60, "5 blocks")
        # The miner reports again right after rig.config sets 1 worker.
        wait_for(lambda: '"workers": 1' in str(
            d.query("SELECT status FROM rig_reports WHERE rig_id='pi01'")), 10, "rig report")
    finally:
        miner.terminate()
        output = miner.communicate(timeout=10)[0]
    assert d.height() >= 5
    assert "Logged in as pi01.itest" in output
    assert "BLOCK FOUND" in output
    flags_row = d.query("SELECT flags, status FROM rig_reports WHERE rig_id='pi01'")[0]
    assert json.loads(flags_row[0]) == [{"name": "jsmith", "token": "token-for-jsmith"}]
    assert json.loads(flags_row[1])["workers"] == 1
    assert "Block 5 found by rig pi01 (worker itest)" in d.log()
    # Restart: the chain must come back by replaying the saved blocks.
    height = d.height()
    d.stop()
    d.start()
    ready = [line for line in d.log().splitlines() if "node ready" in line]
    assert len(ready) == 2
    assert f"height {height}," in ready[-1]


# ---------- Logging in ----------

def test_wrong_key_refused(daemon: Daemon) -> None:
    m = FakeMiner("127.0.0.1", daemon.port)
    assert error_code(m.login("pi01.x", "wrong-key")) == ERR_UNAUTHORIZED
    m.close()


def test_unknown_rig_refused(daemon: Daemon) -> None:
    m = FakeMiner("127.0.0.1", daemon.port)
    assert error_code(m.login("pi99.x", RIG_KEY)) == ERR_UNAUTHORIZED
    m.close()


def test_personal_miner_off_by_default(daemon: Daemon) -> None:
    m = FakeMiner("127.0.0.1", daemon.port)
    assert error_code(m.login("cc" + "a" * 40, "")) == ERR_UNAUTHORIZED
    m.close()


def test_authorize_before_subscribe(daemon: Daemon) -> None:
    m = FakeMiner("127.0.0.1", daemon.port)
    reply = m.call("mining.authorize", ["pi01.x", RIG_KEY])
    assert error_code(reply) == ERR_NOT_SUBSCRIBED
    m.close()


def test_submit_before_login(daemon: Daemon) -> None:
    m = FakeMiner("127.0.0.1", daemon.port)
    m.call("mining.subscribe", [])
    assert error_code(m.call("mining.submit", ["pi01.x", "1", "00000000"])) == ERR_UNAUTHORIZED
    m.close()


def test_garbage_does_not_kill_the_connection(daemon: Daemon, rig: FakeMiner) -> None:
    rig.file.write(b"this is not json\n")
    rig.file.flush()
    message = rig.read_message()
    while "method" in message:   # skip notifications (jobs) sent before the reply
        message = rig.read_message()
    assert message["error"][1] == "not valid JSON"
    assert error_code(rig.call("no.such.method", [])) == 20
    assert rig.call("rig.flags", [[]])["result"] is True


# ---------- After login ----------

def test_login_sends_config_difficulty_and_clean_job(rig: FakeMiner) -> None:
    job = rig.wait_job()
    assert job.clean is True
    assert len(job.prefix) == 76
    assert rig.difficulty >= 1
    assert rig.configs[0] == {"workers": 1, "paused": False,
                              "temp_pause_c": 75, "temp_resume_c": 68}


def test_city_rig_gets_one_worker(daemon: Daemon) -> None:
    m = FakeMiner("127.0.0.1", daemon.port)
    assert m.login("pi-train.main", CITY_KEY)["result"] is True
    m.wait_job()
    assert m.configs[0]["workers"] == 1
    m.close()


def test_block_pays_mine_escrow_with_rig_in_coinbase(daemon: Daemon, rig: FakeMiner) -> None:
    job = rig.wait_job()
    before = daemon.height()
    assert rig.submit(job, rig.solve(job))["result"] is True
    wait_for(lambda: daemon.height() > before, 10, "the new block")
    data = json.loads(daemon.query("SELECT data FROM blocks ORDER BY height DESC LIMIT 1")[0][0])
    coinbase = data["txs"][0]
    assert coinbase["memo"] == f"rig:pi01 x:{rig.extranonce1}"
    genesis = json.loads(daemon.query("SELECT data FROM blocks WHERE height = 0")[0][0])
    escrow = [t["to"] for t in genesis["txs"] if t["memo"] == "system MINE_ESCROW"][0]
    assert coinbase["to"] == escrow
    # A new block means a new clean job.
    new_job = rig.wait_job(newer_than=job)
    assert new_job.clean is True


def test_duplicate_share(rig: FakeMiner) -> None:
    job = rig.wait_job()
    nonce = rig.bad_nonce(job)  # any nonce works for the duplicate check
    rig.submit(job, nonce)
    assert error_code(rig.submit(job, nonce)) == ERR_DUPLICATE


def test_low_difficulty_share(rig: FakeMiner) -> None:
    job = rig.wait_job()
    assert error_code(rig.submit(job, rig.bad_nonce(job))) == ERR_LOW_DIFFICULTY


def test_stale_job_after_new_block(rig: FakeMiner) -> None:
    old = rig.wait_job()
    rig.submit(old, rig.solve(old))
    rig.wait_job(newer_than=old)
    assert error_code(rig.submit(old, rig.solve(old, start=0))) == ERR_JOB_NOT_FOUND


def test_share_bound_to_session(daemon: Daemon, rig: FakeMiner) -> None:
    # Another rig may not submit pi01's job (LAB TOGGLE bind_shares_to_session).
    job = rig.wait_job()
    thief = FakeMiner("127.0.0.1", daemon.port)
    thief.login("pi-train.thief", CITY_KEY)
    assert error_code(thief.submit(job, rig.solve(job))) == ERR_JOB_NOT_FOUND
    assert error_code(rig.submit(job, 0, worker="pi-train.thief")) == ERR_UNAUTHORIZED
    thief.close()


def test_rig_status_saved(daemon: Daemon, rig: FakeMiner) -> None:
    status = {"model": "Raspberry Pi 4 Model B", "os_bits": 32, "python": "3.9.2",
              "cores": 4, "workers": 4, "temp_c": 51.2, "paused_reason": "", "khs": 812.0,
              "evil": "x" * 10000}
    assert rig.call("rig.status", [status])["result"] is True
    saved = json.loads(daemon.query("SELECT status FROM rig_reports WHERE rig_id='pi01'")[0][0])
    assert saved["model"] == "Raspberry Pi 4 Model B"
    assert saved["khs"] == 812.0
    assert "evil" not in saved


def test_rig_flags_saved_and_trimmed(daemon: Daemon, rig: FakeMiner) -> None:
    flags = [{"name": "akoval", "token": "t1"}, {"name": "x" * 500, "token": "t2"}, "junk"]
    assert rig.call("rig.flags", [flags])["result"] is True
    saved = json.loads(daemon.query("SELECT flags FROM rig_reports WHERE rig_id='pi01'")[0][0])
    assert saved[0] == {"name": "akoval", "token": "t1"}
    assert len(saved[1]["name"]) == 32
    assert len(saved) == 2
