"""Chatty background services across 200 steps with scheduler-driven log reclaim.

Case 16 of the envlink P1 fault matrix (break-nat_v4.md). Four background services write to
stdout and stderr without end, into the logs of the jobs that started them; 200 commands follow,
each carrying in ``gc`` the results the scheduler has already persisted. See conftest for how to
run.
"""

from __future__ import annotations

import asyncio
import os
import shlex
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("SPLEEF_E2E_ENVLINK") != "1",
        reason="opt-in: SPLEEF_E2E_ENVLINK=1 with Docker and Go",
    ),
]

SERVICES = [f"svc-{k}" for k in range(4)]
STEPS = 200
RECLAIM_SERVICES_AT = 100
JOB_CAP = 64 << 20
LOGS_BUDGET = 240 << 20
ALIVE = "pgrep -c -f 'svc-loo[p]-'"  # the bracket keeps pgrep's own shell out of the count


def _service(k: int) -> str:
    loop = (
        "while [ ! -e /work/go ]; do sleep 0.05; done; "
        "while :; do seq 1 20000; seq 1 20000 >&2; sleep 0.02; done"
    )
    return f"sh -c {shlex.quote(loop)} svc-loop-{k} & echo started-{k}"


def _step_output(i: int) -> bytes:
    return b"step-%d\n" % i + b"".join(b"%d\n" % n for n in range(1, 201))


def _wrapped(logs: str, rid: str) -> str:
    """Shell test: both streams of ``rid`` have written more than their head and ring hold."""
    checks = [
        f'set -- $(od -An -t u8 -j 8 -N 24 {logs}/{rid}/{stream}.idx) && [ "$1" -gt $(($2 + $3)) ]'
        for stream in ("out", "err")
    ]
    return " && ".join(checks)


async def _logged(lane: Any, box: Any, path: str) -> int:
    """Bytes of output held under ``path``: head and ring files, which the caps govern."""
    script = (
        f"find {path} \\( -name '*.head' -o -name '*.ring' \\) -exec stat -c %s {{}} + "
        "| awk '{s += $1} END {print s + 0}'"
    )
    return int(await lane.off(box.sh, script))


async def _assert_bounded(lane: Any, box: Any, logs: str, services: list[str]) -> None:
    total = await _logged(lane, box, logs)
    assert total <= LOGS_BUDGET, f"logs/ holds {total} bytes, above the {LOGS_BUDGET} budget"
    for rid in services:
        size = await _logged(lane, box, f"{logs}/{rid}")
        assert size <= JOB_CAP, f"{rid} log holds {size} bytes, above the per-job cap"


async def test_chatty_services_across_200_steps_with_log_reclaim(
    lane: Any, make_env: Any, open_client: Any
) -> None:
    box = make_env()
    logs = f"{lane.STATE}/logs"
    client = await open_client(box, "s-c16")
    for k, rid in enumerate(SERVICES):
        started = await asyncio.wait_for(client.exec(rid, lane.counted(rid, _service(k))), 30)
        assert (started.exit_code, started.stdout) == (0, b"started-%d\n" % k)
    await lane.off(box.sh, "touch /work/go")

    persisted: list[str] = []
    for i in range(STEPS):
        rid = f"step-{i}"
        # E keeps the newest finished log, so the previous step is re-listed one step later.
        gc = persisted[-2:]
        if i == RECLAIM_SERVICES_AT:
            for service in SERVICES:
                await lane.off(box.wait, _wrapped(logs, service), 180, f"{service} log wraps")
            await _assert_bounded(lane, box, logs, SERVICES)
            gc = [*gc, *SERVICES]
        command = lane.counted(rid, f"echo {rid}; seq 1 200")
        outcome = await asyncio.wait_for(client.exec(rid, command, gc=gc), 60)
        assert (outcome.exit_code, outcome.stdout, outcome.truncated) == (
            0,
            _step_output(i),
            False,
        ), rid
        persisted.append(rid)
        if i == RECLAIM_SERVICES_AT:
            await lane.off(
                box.wait,
                f"! ls -d {logs}/svc-* >/dev/null 2>&1 && "
                f"! ls -l /proc/[0-9]*/fd 2>/dev/null | grep -q '{logs}/svc-'",
                30,
                "service logs deleted and no longer held open",
            )
        if i % 20 == 19:
            await _assert_bounded(lane, box, logs, SERVICES if i < RECLAIM_SERVICES_AT else [])

    ran_twice = await lane.off(
        box.sh,
        'for f in /work/*.count; do [ "$(wc -l < $f)" -eq 1 ] || echo $f; done',
    )
    assert ran_twice == "", f"commands that ran more than once: {ran_twice}"
    assert await lane.off(box.sh, "ls /work/*.count | wc -l") == f"{STEPS + len(SERVICES)}\n"
    assert (await lane.off(box.sh, f"ls {logs}")).split() == ["step-198", "step-199"]
    assert await _logged(lane, box, logs) < 1 << 20
    assert (await lane.off(box.sh, ALIVE)).strip() == str(len(SERVICES))

    # The protocol keeps the newest result and answers an older one as reclaimed, never re-run.
    newest = await asyncio.wait_for(client.exec("step-199", "true"), 30)
    assert (newest.stdout, newest.reclaimed) == (_step_output(199), False)
    old = await asyncio.wait_for(client.exec("step-5", "true"), 30)
    assert (old.exit_code, old.stdout, old.reclaimed) == (0, b"", True)
    assert await lane.off(box.count, "step-5") == 1
