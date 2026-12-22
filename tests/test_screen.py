"""screen.py: finding the small screen, reading the status, drawing. No Pi needed."""
from __future__ import annotations

import ast
import json
import sys
import time
from pathlib import Path

import pytest
from daemon_helpers import MINER

sys.path.insert(0, str(MINER.parent))
import miner  # noqa: E402
import screen  # noqa: E402

SOURCE = (MINER.parent / "screen.py").read_text()
HDMI = (0, "vc4drmfb")
PANEL = (1, "fb_ili9486")


def test_runs_on_python_3_9_with_the_standard_library_only() -> None:
    tree = ast.parse(SOURCE, feature_version=(3, 9))
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            used.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            used.add((node.module or "").split(".")[0])
    assert used <= set(sys.stdlib_module_names) | {"__future__"}


@pytest.mark.parametrize("boards, marker, kind", [
    ([HDMI, PANEL], "gpio:resistance:mhs35:90:480:320", "panel"),
    ([HDMI, PANEL], "", "panel"),
    ([(0, "BCM2708 FB"), PANEL], "", "panel"),
    ([(0, "fb_ili9341")], "", "panel"),
    ([HDMI], "hdmi:resistance:5:0:800:480", "hdmi"),
    ([HDMI], "", ""),                                   # a normal monitor is not ours to take
    ([HDMI], "gpio:resistance:mhs35:90:480:320", ""),   # installed, but the driver is not there
    ([], "hdmi:resistance:5:0:800:480", ""),
])
def test_find_kind(boards: list, marker: str, kind: str) -> None:
    assert screen.find_kind(boards, marker) == kind


def test_pick_framebuffer() -> None:
    assert screen.pick_framebuffer([HDMI, PANEL], "panel", False) == 1
    assert screen.pick_framebuffer([HDMI, PANEL], "panel", True) == 0   # fbcp copies 0 to 1
    assert screen.pick_framebuffer([HDMI], "hdmi", False) == 0
    assert screen.pick_framebuffer([HDMI], "panel", False) is None      # still starting
    assert screen.pick_framebuffer([], "panel", False) is None


def test_lcd_show_marker(tmp_path: Path) -> None:
    folder = tmp_path / "home" / "pi" / "LCD-show"
    folder.mkdir(parents=True)
    (folder / ".have_installed").write_text("hdmi:resistance:5:0:800:480\n")
    assert screen.lcd_show_marker(str(tmp_path / "home"), "/none").startswith("hdmi:")
    assert screen.lcd_show_marker("/none", "/none") == ""


def test_font_has_every_letter() -> None:
    assert len(screen.FONT) == 95 * 5


def test_miner_status_file_reaches_the_screen(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    m = miner.Miner(miner.parse_args(["--pool", "h:1", "--rig", "pi03", "--key", "sekrit",
                                      "--status-file", str(path)]))
    m.speed_hs, m.blocks, m.flag_names, m.pause_reasons = 812_000, 2, ["jsmith"], set()
    m.write_status_file()
    assert "sekrit" not in path.read_text()
    status = screen.read_status(str(path), time.time())
    assert status["rig"] == "pi03" and status["blocks"] == 2 and status["flags"] == ["jsmith"]
    assert screen.speed_text(status) == "812 kH/s"
    assert screen.state_text(status, screen.SKIN) == ("MINING", True)
    # Old news means the miner stopped.
    assert screen.read_status(str(path), time.time() + 90) is None


def test_no_status_file_is_fine(tmp_path: Path) -> None:
    m = miner.Miner(miner.parse_args(["--pool", "h:1", "--rig", "r"]))
    m.write_status_file()
    m.status_file = str(tmp_path / "no" / "folder.json")
    m.write_status_file()


@pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"time": "x"}'])
def test_broken_status_file(tmp_path: Path, text: str) -> None:
    path = tmp_path / "status.json"
    path.write_text(text)
    assert screen.read_status(str(path), time.time()) is None


def test_state_text() -> None:
    skin = dict(screen.SKIN, producing="generating")
    assert screen.state_text({"paused": []}, skin) == ("GENERATING", True)
    assert screen.state_text({"paused": ["hot"]}, skin) == ("TOO HOT, RESTING", False)
    assert screen.state_text({"paused": ["server"]}, skin) == ("PAUSED", False)


@pytest.mark.parametrize("link, joined, addresses, title", [
    ("ok", True, [], "NO NETWORK"),
    ("ok", False, ["10.0.0.9"], "NOT SET UP YET"),
    ("connecting", True, ["10.0.0.9"], "CONNECTING"),
    ("no_name", True, ["10.0.0.9"], "SERVER NOT FOUND"),
    ("no_answer", True, ["10.0.0.9"], "NO ANSWER"),
    ("refused", True, ["10.0.0.9"], "RIG KEY REFUSED"),
    (None, True, ["10.0.0.9"], "MINER STOPPED"),
])
def test_problems(link, joined: bool, addresses: list, title: str) -> None:
    status = {"paused": ["offline"], "link": link, "server": "a.lab:3333"} if link else None
    lines = screen.problem(status, joined, addresses, "a.lab", True)
    assert lines[0] == title
    canvas = screen.Canvas(480, 320, 16)
    screen.draw(canvas, status, screen.SKIN, addresses, [], False, "pi", lines)


def test_no_problem_while_mining() -> None:
    assert screen.problem({"paused": ["hot"]}, True, ["10.0.0.9"], "a.lab", True) is None


def test_miner_says_why_it_is_offline(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "status.json"
    errors = {"no_name": miner.socket.gaierror("no such name"),
              "no_answer": ConnectionRefusedError("refused"),
              "refused": miner.LoginRefused("wrong rig key")}
    for link, error in errors.items():
        m = miner.Miner(miner.parse_args(["--pool", "a.lab:3333", "--rig", "r", "--workers", "1",
                                          "--status-file", str(path)]))

        def fail(problem=error):
            raise problem

        def stop(seconds):
            raise KeyboardInterrupt
        monkeypatch.setattr(m, "session", fail)
        monkeypatch.setattr(m, "wait", stop)
        monkeypatch.setattr(m, "start_workers", lambda: None)
        with pytest.raises(KeyboardInterrupt):
            m.run()
        m.write_status_file()
        assert json.loads(path.read_text())["link"] == link


@pytest.mark.parametrize("width, height, bits", [(480, 320, 16), (320, 480, 16), (320, 240, 16),
                                                 (800, 480, 32), (1024, 600, 24)])
def test_draws_on_any_screen(width: int, height: int, bits: int) -> None:
    odd = {"rig": "x" * 200, "flags": ["é" * 500, 7], "khs": "?", "temp_c": None, "paused": None}
    for status in (None, {}, odd):
        for party in (True, False):
            canvas = screen.Canvas(width, height, bits)
            screen.draw(canvas, status, screen.SKIN, [], [1, 2, 3], party, "pi")
            assert len(canvas.rows) == height
            assert all(len(row) == width * bits // 8 for row in canvas.rows)


def test_only_changed_rows_are_sent(tmp_path: Path) -> None:
    folder = tmp_path / "fb1"
    folder.mkdir()
    for name, value in {"virtual_size": "8,4", "bits_per_pixel": "16", "stride": "20"}.items():
        (folder / name).write_text(value + "\n")
    device = tmp_path / "device"
    device.write_bytes(b"\xee" * 80)
    lcd = screen.Screen(1, str(tmp_path), str(device))
    canvas = screen.Canvas(8, 4, 16)
    canvas.box(0, 1, 8, 1, (255, 0, 0))
    lcd.show(canvas)
    data = device.read_bytes()
    assert data[20:36] == b"\x00\xf8" * 8       # red in 16-bit color, on row 1
    assert data[36:40] == b"\xee" * 4           # the gap at the end of a row is not touched
    device.write_bytes(b"\xee" * 80)
    canvas.box(0, 3, 1, 1, (0, 0, 255))
    lcd.show(canvas)
    data = device.read_bytes()
    assert data[:60] == b"\xee" * 60 and data[60:62] == b"\x1f\x00"


def test_skin_falls_back(monkeypatch) -> None:
    def down(*args, **kwargs):
        raise OSError("no route")
    monkeypatch.setattr(screen.urllib.request, "urlopen", down)
    assert screen.fetch_skin("h:3333", screen.SKIN) == (screen.SKIN, False)
    assert screen.parse_color("red", (1, 2, 3)) == (1, 2, 3)
    assert json.dumps(screen.SKIN)


def test_waits_for_a_late_screen_driver(monkeypatch) -> None:
    answers = iter([[], [HDMI], [HDMI, PANEL]])
    monkeypatch.setattr(screen, "framebuffers", lambda: next(answers))
    monkeypatch.setattr(screen, "fbcp_running", lambda: False)
    monkeypatch.setattr(screen.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(screen, "Screen", lambda index: index)
    assert screen.wait_for_screen("panel") == 1
