"""Exec semantics that must hold without a fault: re-attach, background processes, runaway output.

Cases 7, 8 and 9 of the envlink P1 fault matrix (break-nat_v4.md). See conftest for how to run.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("SPLEEF_E2E_ENVLINK") != "1",
        reason="opt-in: SPLEEF_E2E_ENVLINK=1 with Docker and Go",
    ),
]

JOB_CAP = 64 << 20


async def test_restarted_client_reattaches_and_gets_the_stored_result(
    lane: Any, make_env: Any, open_client: Any
) -> None:
    """Case 7: a new client process attaches to the session; the same rid is not run again."""
    box = make_env()
    command = lane.counted("c7", "seq 1 5000")
    first = await open_client(box, "s-c7")
    original = await asyncio.wait_for(first.exec("c7", command), 60)

    # The first client is dropped without closing (a crashed scheduler): its connection is
    # still open when the replacement attaches, and the env fences it.
    second = await open_client(box, "s-c7")
    again = await asyncio.wait_for(second.exec("c7", command), 60)

    assert again.stdout == original.stdout == b"".join(b"%d\n" % i for i in range(1, 5001))
    assert again.exit_code == original.exit_code == 0
    assert await lane.off(box.count, "c7") == 1


async def test_background_process_does_not_hold_exec_open(
    lane: Any, make_env: Any, open_client: Any
) -> None:
    """Case 8: ``nohup ... &`` returns at once and the background process survives."""
    box = make_env()
    client = await open_client(box, "s-c8")

    detached = await asyncio.wait_for(
        client.exec("c8-nohup", "nohup sleep 300 > /dev/null 2>&1 & echo started"), 20
    )
    # Without redirection the background process keeps the output pipe open; exec still ends
    # when the main process exits (spec 6.3 step 5).
    attached = await asyncio.wait_for(client.exec("c8-pipe", "sleep 301 & echo also"), 20)

    assert (detached.exit_code, detached.stdout) == (0, b"started\n")
    assert (attached.exit_code, attached.stdout) == (0, b"also\n")
    alive = await lane.off(box.sh, "pgrep -x -a sleep")
    assert "sleep 300" in alive and "sleep 301" in alive, alive


async def test_runaway_output_is_truncated_to_head_and_tail(
    lane: Any, make_env: Any, open_client: Any
) -> None:
    """Case 9: about 214 MB of output keeps head and tail and stays within the job cap."""
    box = make_env()
    client = await open_client(box, "s-c9")
    last = 25_000_000

    result = await asyncio.wait_for(client.exec("c9", f"seq 1 {last}", timeout_s=120), 180)

    assert result.exit_code == 0
    assert result.truncated
    assert result.stdout.startswith(b"1\n2\n3\n4\n5\n")
    assert result.stdout.endswith(b"%d\n%d\n" % (last - 1, last))
    assert len(result.stdout) <= 8 << 20
    job_logs = int((await lane.off(box.sh, f"du -sb {lane.STATE}/logs/c9")).split()[0])
    all_logs = int((await lane.off(box.sh, f"du -sb {lane.STATE}/logs")).split()[0])
    assert job_logs <= JOB_CAP, job_logs
    assert all_logs <= 240 << 20, all_logs
