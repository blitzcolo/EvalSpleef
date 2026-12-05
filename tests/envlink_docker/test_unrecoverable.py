"""Faults the session must not paper over: they surface as SessionLost (SandboxLost), or are refused.

Cases 11, 12 and 13 of the envlink P1 fault matrix (break-nat_v4.md). See conftest for how to run.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest

from evalspleef.envlink import SessionLost
from evalspleef.spi.errors import SandboxLost

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("SPLEEF_E2E_ENVLINK") != "1",
        reason="opt-in: SPLEEF_E2E_ENVLINK=1 with Docker and Go",
    ),
]


async def test_container_restart_voids_the_session(
    lane: Any, make_env: Any, open_client: Any
) -> None:
    """Case 11: a restarted container is a new generation, even with its state directory kept."""
    box = make_env()
    client = await open_client(box, "s-c11")
    before = await asyncio.wait_for(client.exec("c11-before", "echo up"), 60)
    assert before.stdout == b"up\n"

    await lane.off(lane.docker, "restart", "-t", "0", box.name)
    await lane.off(box.start_agent)

    with pytest.raises(SessionLost) as lost:
        await asyncio.wait_for(client.exec("c11-after", lane.counted("c11-after", "true")), 120)
    assert isinstance(lost.value, SandboxLost)
    assert lost.value.reason in ("incarnation_changed", "rejected"), lost.value
    assert await lane.off(box.count, "c11-after") == 0


async def test_killed_shim_makes_the_job_unknown(
    lane: Any, make_env: Any, open_client: Any
) -> None:
    """Case 12: the shim dies while its job runs; the job's outcome is unknowable."""
    box = make_env()
    client = await open_client(box, "s-c12")
    job = asyncio.create_task(client.exec("c12", lane.counted("c12", "sleep 300")))
    await lane.off(box.wait, "[ -s /work/c12.count ]", 30, "job start")

    await lane.off(box.sh, "kill -9 $(pgrep -f '^/opt/envlink/env-agent shim')")

    with pytest.raises(SessionLost) as lost:
        await asyncio.wait_for(job, 60)
    assert lost.value.reason == "job_unknown", lost.value
    assert "sleep 300" in await lane.off(box.sh, "pgrep -x -a sleep")


async def test_clone_is_refused_while_the_original_answers(
    lane: Any, relay: Any, make_env: Any, open_client: Any
) -> None:
    """Case 13: a second env-agent with the same env_id is refused; the session carries on."""
    box = make_env()
    client = await open_client(box, "s-c13")
    clone = make_env(env_id=box.env_id)

    await lane.off(clone.wait, f"grep -q clone_suspected {lane.AGENT_LOG}", 60, "clone refusal")

    outcome = await asyncio.wait_for(client.exec("c13", lane.counted("c13", "echo original")), 60)
    assert outcome.stdout == b"original\n"
    assert await lane.off(box.count, "c13") == 1
    assert await lane.off(clone.sh, "ls /work") == ""
    assert "ALERT clone_suspected" in await lane.off(relay.logs)
