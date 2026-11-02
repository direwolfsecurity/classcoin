"""miner.py pieces, tested without a server. Also checks the Pi rules."""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import chain
from daemon_helpers import MINER

sys.path.insert(0, str(MINER.parent))
import miner  # noqa: E402

ALLOWED_IMPORTS = {"__future__", "argparse", "hashlib", "hmac", "json", "multiprocessing",
                   "os", "queue", "signal", "socket", "struct", "sys", "time"}


def test_runs_on_python_3_9_syntax() -> None:
    source = MINER.read_text()
    ast.parse(source, feature_version=(3, 9))
    assert "from __future__ import annotations" in source


def test_standard_library_only() -> None:
    tree = ast.parse(MINER.read_text())
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            used.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            used.add((node.module or "").split(".")[0])
    assert used <= ALLOWED_IMPORTS, used - ALLOWED_IMPORTS


def test_midstate_scan_matches_chain_hash() -> None:
    header = chain.Header(1, b"\x11" * 32, b"\x22" * 32, 1_700_000_000, chain.MAX_BITS, 0)
    prefix = header.prefix()
    target = chain.MAX_TARGET.to_bytes(32, "big")
    found = miner.scan_nonces(prefix, target, 0, 200)
    expected = [n for n in range(200)
                if chain.hash_meets_target(header.with_nonce(n).hash(), header.bits)]
    assert [n for n, _digest in found] == expected
    for nonce, digest in found:
        assert digest == header.with_nonce(nonce).hash()
        assert miner.block_hash(prefix, nonce) == digest


def test_nonce_slices_cover_everything() -> None:
    for count in (1, 3, 4):
        slices = [miner.nonce_slice(i, count) for i in range(count)]
        assert slices[0][0] == 0
        assert slices[-1][1] == 2**32
        for (_, end), (start, _) in zip(slices, slices[1:]):
            assert end == start


def test_bits_to_target_matches_server() -> None:
    for bits in (0x1D00FFFF, chain.MAX_BITS, 0x04123456, 0x01120000):
        assert int.from_bytes(miner.bits_to_target_bytes(bits), "big") == \
            chain.bits_to_target(bits)


def test_read_flags(tmp_path: Path) -> None:
    (tmp_path / "jsmith").write_text("abc123\n")
    (tmp_path / "akoval").write_text("x" * 1000)
    (tmp_path / ".hidden").write_text("no")
    (tmp_path / "folder").mkdir()
    secret = tmp_path.parent / "secret.txt"
    secret.write_text("rig key!")
    os.symlink(secret, tmp_path / "sneaky")
    flags = miner.read_flags(str(tmp_path))
    assert flags == [{"name": "akoval", "token": "x" * miner.MAX_TOKEN_BYTES},
                     {"name": "jsmith", "token": "abc123"}]


def test_missing_flags_dir_is_empty() -> None:
    assert miner.read_flags("/no/such/folder") == []


def test_status_line_format() -> None:
    args = miner.parse_args(["--pool", "h:1", "--rig", "pi03", "--key", "k"])
    m = miner.Miner(args)
    m.speed_hs = 812_000
    m.shares_ok, m.shares_bad, m.blocks = 14, 0, 1
    m.flag_names = ["jsmith", "akoval"]
    m.pause_reasons = set()
    assert m.status_line() == \
        "Speed: 812 kH/s | Shares: 14 ok, 0 bad | Blocks: 1 | Flags: jsmith, akoval"


def test_worker_defaults() -> None:
    city = miner.Miner(miner.parse_args(["--pool", "h:1", "--rig", "r", "--rig-class", "city"]))
    assert city.worker_count() == 1
    dedicated = miner.Miner(miner.parse_args(["--pool", "h:1", "--rig", "r"]))
    assert dedicated.worker_count() == (os.cpu_count() or 1)


def test_config_changes_temps_and_pause() -> None:
    m = miner.Miner(miner.parse_args(["--pool", "h:1", "--rig", "r", "--workers", "1"]))
    m.apply_config({"workers": 1, "paused": True, "temp_pause_c": 70, "temp_resume_c": 60})
    assert m.temp_pause_c == 70 and m.temp_resume_c == 60
    assert "server" in m.pause_reasons and m.paused.value == 1
    m.apply_config({"workers": 1, "paused": False, "temp_pause_c": 60, "temp_resume_c": 65})
    assert m.temp_pause_c == 70  # resume above pause is ignored
    assert "server" not in m.pause_reasons


def test_thermal_pause_and_resume(monkeypatch) -> None:
    m = miner.Miner(miner.parse_args(["--pool", "h:1", "--rig", "r"]))
    m.pause_reasons = set()
    readings = iter([76.0, 70.0, 67.9])
    monkeypatch.setattr(miner, "read_temp_c", lambda: next(readings))
    m.check_temp()
    assert "hot" in m.pause_reasons and m.paused.value == 1   # 76 >= 75: pause
    m.check_temp()
    assert "hot" in m.pause_reasons                            # 70: still too warm
    m.check_temp()
    assert "hot" not in m.pause_reasons and m.paused.value == 0  # 67.9 < 68: go
