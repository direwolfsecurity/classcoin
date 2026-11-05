"""Pausing the whole network is a server setting, not a chain param."""
from __future__ import annotations

import json

import params
from helpers import Player, new_chain
from stratum import Session, StratumServer


class FakeWriter:
    """Pretends to be a socket. Keeps every line we send."""

    def __init__(self) -> None:
        self.lines: list[dict] = []

    def write(self, data: bytes) -> None:
        for line in data.decode("utf-8").splitlines():
            self.lines.append(json.loads(line))

    def methods(self) -> list[str]:
        return [line.get("method", "") for line in self.lines]


def make_server_and_session() -> tuple[StratumServer, Session, FakeWriter]:
    admin = Player()
    the_chain = new_chain(admin)
    server = StratumServer(the_chain, None, {}, 1, 4096)  # type: ignore[arg-type]
    writer = FakeWriter()
    session = Session("s1", "00000001", writer, "test", 1)  # type: ignore[arg-type]
    session.subscribed = True
    session.payout_to = Player().address   # a personal miner, already logged in
    server.sessions.add(session)
    return server, session, writer


def test_paused_is_not_a_chain_param() -> None:
    assert "paused" not in params.PARAMS


def test_pause_stops_jobs_and_resume_sends_clean_job() -> None:
    server, session, writer = make_server_and_session()

    server.set_network_paused(True)
    assert server.rig_config(session)["paused"] is True
    server._send_job(session, clean=True)
    assert "mining.notify" not in writer.methods()

    server.set_network_paused(False)
    assert server.rig_config(session)["paused"] is False
    notifies = [line for line in writer.lines if line.get("method") == "mining.notify"]
    assert len(notifies) == 1
    assert notifies[0]["params"][3] is True   # clean_jobs


def test_unclaimed_after_days_default() -> None:
    assert params.ParamSet().get("unclaimed_after_days") == 7
