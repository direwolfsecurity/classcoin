"""A tiny stratum-lite client for tests. One thread, no worker processes.

Use it from tests:
    m = FakeMiner("127.0.0.1", 3333)
    m.login("pi01.test", "KEY")
    job = m.wait_job()
    nonce = m.solve(job)
    m.submit(job, nonce)

Or from the command line, to mine a few blocks at low difficulty:
    python tests/fake_miner.py --pool 127.0.0.1:3333 --rig pi01 --key KEY --blocks 3
"""
from __future__ import annotations

import argparse
import hashlib
import json
import socket
import struct
import time
from dataclasses import dataclass


@dataclass
class Job:
    job_id: str
    prefix: bytes
    share_target: int
    clean: bool

    def block_target(self) -> int:
        bits = struct.unpack(">I", self.prefix[72:76])[0]
        size = bits >> 24
        mantissa = bits & 0x007FFFFF
        if size <= 3:
            return mantissa >> (8 * (3 - size))
        return mantissa << (8 * (size - 3))


def header_hash(prefix: bytes, nonce: int) -> int:
    data = prefix + struct.pack(">I", nonce)
    return int.from_bytes(hashlib.sha256(hashlib.sha256(data).digest()).digest(), "big")


class FakeMiner:
    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.file = self.sock.makefile("rwb")
        self.next_id = 1
        self.username = ""
        self.jobs: list[Job] = []
        self.configs: list[dict] = []
        self.difficulty = 0
        self.extranonce1 = ""

    def close(self) -> None:
        self.sock.close()

    # ---------- Low level ----------

    def send(self, method: str, params: list, msg_id: int | None = None) -> None:
        line = json.dumps({"id": msg_id, "method": method, "params": params}) + "\n"
        self.file.write(line.encode())
        self.file.flush()

    def read_message(self) -> dict:
        line = self.file.readline()
        if not line:
            raise ConnectionError("server closed the connection")
        message = json.loads(line)
        self._remember(message)
        return message

    def _remember(self, message: dict) -> None:
        method = message.get("method")
        params = message.get("params") or []
        if method == "mining.notify":
            job_id, prefix_hex, target_hex, clean = params
            self.jobs.append(Job(job_id, bytes.fromhex(prefix_hex), int(target_hex, 16), clean))
        elif method == "mining.set_difficulty":
            self.difficulty = params[0]
        elif method == "rig.config":
            self.configs.append(params[0])

    def call(self, method: str, params: list) -> dict:
        """Send a request and wait for ITS reply (notifications are saved on the way)."""
        msg_id = self.next_id
        self.next_id += 1
        self.send(method, params, msg_id)
        while True:
            message = self.read_message()
            if message.get("id") == msg_id and "method" not in message:
                return message

    # ---------- Mining ----------

    def login(self, username: str, key: str) -> dict:
        reply = self.call("mining.subscribe", ["fake_miner"])
        self.extranonce1 = reply["result"][1]
        self.username = username
        return self.call("mining.authorize", [username, key])

    def wait_job(self, newer_than: Job | None = None) -> Job:
        """Wait for a job (newer than `newer_than`, if given)."""
        while True:
            if self.jobs and self.jobs[-1] is not newer_than:
                return self.jobs[-1]
            self.read_message()

    def solve(self, job: Job, want_block: bool = True, start: int = 0) -> int:
        """Find a nonce that beats the block target (or just the share target)."""
        target = job.share_target
        if want_block:
            target = min(target, job.block_target())
        for nonce in range(start, 2**32):
            if header_hash(job.prefix, nonce) <= target:
                return nonce
        raise RuntimeError("no nonce found")

    def bad_nonce(self, job: Job) -> int:
        """Find a nonce that does NOT beat the share target."""
        for nonce in range(2**32):
            if header_hash(job.prefix, nonce) > job.share_target:
                return nonce
        raise RuntimeError("every nonce is good?")

    def submit(self, job: Job, nonce: int, worker: str | None = None) -> dict:
        return self.call("mining.submit", [worker or self.username, job.job_id, "%08x" % nonce])


def main() -> None:
    parser = argparse.ArgumentParser(description="Mine a few blocks with no Pi")
    parser.add_argument("--pool", default="127.0.0.1:3333")
    parser.add_argument("--rig", required=True)
    parser.add_argument("--key", default="")
    parser.add_argument("--blocks", type=int, default=1)
    args = parser.parse_args()
    host, _, port = args.pool.rpartition(":")
    miner = FakeMiner(host, int(port), timeout=600)
    print(miner.login(args.rig + ".fake", args.key))
    job = None
    for _ in range(args.blocks):
        job = miner.wait_job(newer_than=job)
        started = time.time()
        reply = miner.submit(job, miner.solve(job))
        print(f"job {job.job_id}: {reply} in {time.time() - started:.1f} s")
    miner.close()


if __name__ == "__main__":
    main()
