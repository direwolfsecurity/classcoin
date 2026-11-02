"""Start a real classcoind in a temp folder, for integration tests."""
from __future__ import annotations

import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLASSCOIND = ROOT / "server" / "classcoind.py"
MINER = ROOT / "miner" / "miner.py"
RIG_KEY = "test-rig-key-0123456789"
CITY_KEY = "test-city-key-0123456789"

RIGS_TOML = f"""
[rigs.pi01]
key = "{RIG_KEY}"
class = "dedicated"
workers = 1

[rigs.pi-train]
key = "{CITY_KEY}"
class = "city"
city_system = "DCC train control"
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(check, timeout: float, what: str) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return
        time.sleep(0.1)
    raise TimeoutError(f"timed out waiting for {what}")


class Daemon:
    """One classcoind process."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.data_dir = folder / "data"
        self.rigs_file = folder / "rigs.toml"
        if not self.rigs_file.exists():
            self.rigs_file.write_text(RIGS_TOML)
        self.log_file = folder / "classcoind.log"
        self.port = free_port()
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        already = len(self.log())  # only look at log lines from THIS start
        log = open(self.log_file, "a")
        self.process = subprocess.Popen(
            [sys.executable, str(CLASSCOIND), "--data-dir", str(self.data_dir),
             "--rigs", str(self.rigs_file), "--stratum-host", "127.0.0.1",
             "--stratum-port", str(self.port), "--genesis-difficulty", "1"],
            stdout=log, stderr=subprocess.STDOUT)
        wait_for(lambda: f"listening on 127.0.0.1:{self.port}" in self.log()[already:], 20,
                 "classcoind to start")

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            self.process.wait(timeout=10)
            self.process = None

    def log(self) -> str:
        return self.log_file.read_text() if self.log_file.exists() else ""

    def query(self, sql: str, args: tuple = ()) -> list:
        """Read the daemon's database (read-only, safe while it runs)."""
        uri = f"file:{self.data_dir / 'chain.db'}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def height(self) -> int:
        value = self.query("SELECT MAX(height) FROM blocks")[0][0]
        return -1 if value is None else value
