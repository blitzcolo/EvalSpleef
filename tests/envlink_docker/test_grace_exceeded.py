"""A disconnect longer than the grace period, with the env's temporary files checked.

The last P1 case of the envlink fault matrix. The client gives up after its grace (spec 7); the env cannot
know that, so its temporary upload stays registered until the session ends for the env side: the
next attach of the session, which fences the old client, removes every registered temporary file
(spec 5.5). The job, unlike the upload, survives: its result is stored and served to the new
client. See conftest for how to run.
"""

from __future__ import annotations

import asyncio
import hashlib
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

# The grace under test, far below the 600 s default so the run stays short.
GRACE_S = 20.0
BIG = 1 << 30
ON_DISK = 32 << 20


async def test_disconnect_past_grace_loses_the_session_and_drops_its_upload(
    lane: Any, make_env: Any, open_client: Any
) -> None:
    box = make_env()
    target, temporary = "/work/grace.bin", "/work/.tmp.g-up"
    registry = f"{lane.STATE}/meta/uploads"
    first = await open_client(box, "s-grace", grace_s=GRACE_S)
    job = asyncio.create_task(first.exec("g-job", lane.counted("g-job", "sleep 20; seq 1 500")))
    await lane.off(box.wait, "[ -s /work/g-job.count ]", 30, "job start")
    write = asyncio.create_task(first.write_file("g-up", target, os.urandom(BIG)))
    await lane.off(
        box.wait,
        f"[ $(stat -c %s {temporary} 2>/dev/null || echo 0) -ge {ON_DISK} ]",
        120,
        "upload under way",
    )

    rule = f"OUTPUT -d {await lane.off(box.relay_ip)} -j DROP"
    await lane.off(box.sh, f"iptables -A {rule}")
    try:
        lost = await asyncio.wait_for(
            asyncio.gather(write, job, return_exceptions=True), 180 + GRACE_S
        )
        # The env still holds what the lost session left: it cannot see the client's grace.
        held = await lane.off(box.sh, f"stat -c %s {temporary}; ls {registry}")
    finally:
        await lane.off(box.sh, f"iptables -D {rule}")

    for error in lost:
        assert isinstance(error, SessionLost), error
        assert isinstance(error, SandboxLost)
        assert error.reason == "grace_exceeded", error
    size, entry = held.split()
    assert ON_DISK <= int(size) < BIG and entry == "g-up.json", held
    assert "missing" in await lane.off(box.sh, f"[ -e {target} ] && echo present || echo missing")

    # The scheduler attaches the session again: the old client's writes can never resume.
    second = await open_client(box, "s-grace", attach_timeout_s=300)
    left = await lane.off(box.sh, f"ls -A /work; ls -A {registry}")
    assert ".tmp.g-up" not in left and "g-up.json" not in left, left
    assert "grace.bin" not in left, left

    outcome = await asyncio.wait_for(second.exec("g-job", "true"), 120)
    assert (outcome.exit_code, outcome.stdout) == (0, b"".join(b"%d\n" % i for i in range(1, 501)))
    assert await lane.off(box.count, "g-job") == 1
    # The rid of the dropped upload names a new transfer now, from nothing.
    small = os.urandom(1 << 20)
    await asyncio.wait_for(second.write_file("g-up", target, small), 120)
    assert await lane.off(box.sh, f"sha256sum {target}") == (
        f"{hashlib.sha256(small).hexdigest()}  {target}\n"
    )
    assert await lane.off(box.sh, f"ls -A {registry}") == ""
