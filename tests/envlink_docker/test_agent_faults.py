"""env-agent deaths the session must survive: jobs live on under their shims, state reconciles.

Cases 2, 6 and 10 of the envlink P1 fault matrix (break-nat_v4.md). See conftest for how to run.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any

import pytest

AGENT = "/opt/envlink/env-agent"

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("SPLEEF_E2E_ENVLINK") != "1",
        reason="opt-in: SPLEEF_E2E_ENVLINK=1 with Docker and Go",
    ),
]

SHIM = f"pgrep -f '^{AGENT} shim' | sort"


def _lines(n: int, prefix: bytes = b"") -> bytes:
    return b"".join(b"%s%d\n" % (prefix, i) for i in range(1, n + 1))


async def test_agent_killed_with_a_job_running(lane: Any, make_env: Any, open_client: Any) -> None:
    """Case 2: kill -9 env-agent mid-job; the job keeps running under its shim and ends once."""
    box = make_env()
    client = await open_client(box, "s-c2")
    body = (
        "i=1; while [ $i -le 80 ]; do echo tick-$i; "
        "[ $i -eq 30 ] && touch /work/c2.mid; i=$((i+1)); sleep 0.1; done"
    )
    job = asyncio.create_task(client.exec("c2", lane.counted("c2", body)))
    await lane.off(box.wait, "[ -s /work/c2.count ]", 30, "job start")
    shim = await lane.off(box.sh, SHIM)

    await lane.off(box.kill_agent)
    await lane.off(box.wait, "[ -e /work/c2.mid ]", 30, "job progress without env-agent")
    assert await lane.off(box.sh, SHIM) == shim, "the shim did not survive env-agent's death"
    await lane.off(box.start_agent)

    outcome = await asyncio.wait_for(job, 120)
    assert (outcome.exit_code, outcome.stdout) == (0, _lines(80, b"tick-"))
    assert await lane.off(box.count, "c2") == 1
    assert client.disconnects


async def test_unacked_completion_is_reconciled_after_agent_restart(
    lane: Any, relay: Any, make_env: Any, open_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case 6: the job ends while the relay is down, env-agent restarts, the event is re-sent."""
    box = make_env()
    tap = lane.InboxTap(monkeypatch)
    client = await open_client(box, "s-c6")
    job = asyncio.create_task(client.exec("c6", lane.counted("c6", "sleep 3; seq 1 4000")))
    await lane.off(box.wait, "[ -s /work/c6.count ]", 30, "job start")

    await lane.off(relay.kill)
    record = f"{lane.STATE}/meta/jobs/c6.json"
    await lane.off(box.wait, f"grep -q '\"finished\":true' {record}", 30, "end record")
    assert '"event_acked":false' in await lane.off(box.sh, f"cat {record}")
    await lane.off(box.kill_agent)
    await lane.off(box.start_agent)
    await lane.off(relay.start)

    outcome = await asyncio.wait_for(job, 120)
    assert (outcome.exit_code, outcome.stdout) == (0, _lines(4000))
    assert await lane.off(box.count, "c6") == 1
    exited = tap.of("c6", "job", state="exited")
    # The final event can arrive twice on the wire: re-sent as unacknowledged after the reset
    # (spec 6.4) and as the answer to the re-sent exec (spec 5.4). Both copies must be the
    # same record; the caller gets one outcome.
    assert 1 <= len(exited) <= 2, exited
    assert len({(e["exit_code"], str(e["end_off"]), e["duration_s"]) for e in exited}) == 1
    await lane.off(box.wait, f"grep -q '\"event_acked\":true' {record}", 30, "event ack")


BIG = 1 << 30


async def test_large_write_resumes_across_agent_restart(
    lane: Any, make_env: Any, open_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case 10: a 1 GiB write survives env-agent's restart midway; no partial target appears."""
    box = make_env()
    tap = lane.InboxTap(monkeypatch)
    client = await open_client(box, "s-c10")
    data = os.urandom(BIG)
    target, temporary = "/work/big.bin", "/work/.tmp.c10"
    # A sampler records the target's size whenever it exists, from before the write starts.
    await lane.off(
        box.sh,
        f"nohup sh -c 'while :; do [ -e {target} ] && stat -c %s {target} >> /work/seen; "
        "sleep 0.02; done' >/dev/null 2>&1 & echo $! > /work/sampler.pid",
    )
    write = asyncio.create_task(client.write_file("c10", target, data))
    await lane.off(
        box.wait,
        f"[ $(stat -c %s {temporary} 2>/dev/null || echo 0) -ge {BIG * 2 // 5} ]",
        300,
        "40% of the write on disk",
    )
    await lane.off(box.kill_agent)
    assert "missing" in await lane.off(box.sh, f"[ -e {target} ] && echo present || echo missing")
    await lane.off(box.start_agent)

    await asyncio.wait_for(write, 900)
    assert await lane.off(box.sh, f"sha256sum {target}") == (
        f"{hashlib.sha256(data).hexdigest()}  {target}\n"
    )
    resumed = [int(str(r["have"])) for r in tap.of("c10", "fput.r")]
    assert any(have > 0 for have in resumed), f"the write restarted from zero: {resumed}"
    await lane.off(box.sh, "kill $(cat /work/sampler.pid)")
    seen = {int(size) for size in (await lane.off(box.sh, "cat /work/seen")).split()}
    assert seen == {BIG}, f"a partial target was visible: {sorted(seen)[:5]}"
