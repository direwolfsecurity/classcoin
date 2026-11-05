"""A fake rig: mines like fake_miner AND sends scripted rig.flags reports.

Lets us test King of the Hill, takeovers and payouts with no Pi at all.
"""
from __future__ import annotations

from fake_miner import FakeMiner, Job


class FakeRig(FakeMiner):
    """A FakeMiner that can also report flags."""

    def report_flags(self, flags: dict[str, str]) -> dict:
        """Send rig.flags like the real miner (alias -> token). Waits for the reply."""
        items = [{"name": name, "token": token} for name, token in flags.items()]
        return self.call("rig.flags", [items])

    def mine_block(self, last_job: Job | None = None) -> Job:
        """Wait for a job, solve it as a whole block, submit it. Returns the job."""
        job = self.wait_job(newer_than=last_job)
        reply = self.submit(job, self.solve(job))
        if reply.get("result") is not True:
            raise RuntimeError(f"block refused: {reply}")
        return job
