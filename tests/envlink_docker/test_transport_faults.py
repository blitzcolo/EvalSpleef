"""Network faults the session must ride through: relay death, blackholes, loss, delay, partition.

Cases 1, 3, 4 and 14 of the envlink P1 fault matrix (break-nat_v4.md). Every resumable case checks
the output hash and that each command ran exactly once (a counter file the command appends to).
See conftest for how to run.
"""

from __future__ import annotations

import asyncio
import hashlib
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


def _lines(n: int) -> bytes:
    return b"".join(b"%d\n" % i for i in range(1, n + 1))


async def _sha256_in(lane: Any, box: Any, path: str) -> str:
    return str((await lane.off(box.sh, f"sha256sum {path}")).split()[0])


async def test_relay_killed_mid_transfer_with_a_job_running(
    lane: Any, relay: Any, make_env: Any, open_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case 1: the relay dies during an 8 MiB read; a fresh relay on the same port takes over."""
    box = make_env()
    await lane.off(box.sh, "head -c 8388608 /dev/urandom > /work/c1.bin")
    expected = await _sha256_in(lane, box, "/work/c1.bin")
    client = await open_client(box, "s-c1")
    job = asyncio.create_task(client.exec("c1-job", lane.counted("c1-job", "sleep 4; seq 1 3000")))
    await lane.off(box.wait, "[ -s /work/c1-job.count ]", 30, "job start")

    # At 16 Mbit/s the env is still sending its 4 MiB window when the relay dies, so the rest of
    # the window is lost and the client has to re-request from the offset it holds.
    await lane.off(box.sh, "tc qdisc add dev eth0 root tbf rate 16mbit burst 64kb latency 400ms")
    gate = lane.PumpGate(monkeypatch, "c1-read", threshold=1 << 20)
    read = asyncio.create_task(client.read_file("c1-read", "/work/c1.bin"))
    await asyncio.wait_for(gate.reached.wait(), 60)
    await lane.off(relay.kill)
    gate.release.set()
    await lane.off(relay.start)
    await lane.off(box.sh, "tc qdisc del dev eth0 root")

    blob = await asyncio.wait_for(read, 180)
    outcome = await asyncio.wait_for(job, 180)
    assert hashlib.sha256(blob).hexdigest() == expected
    assert (outcome.exit_code, outcome.stdout) == (0, _lines(3000))
    assert await lane.off(box.count, "c1-job") == 1
    assert client.disconnects, "the client never saw the path go down"


@pytest.mark.parametrize("seconds", [10, 60, 300])
async def test_blackhole_then_resume(
    lane: Any, make_env: Any, open_client: Any, seconds: int
) -> None:
    """Case 3: env-to-relay packets are dropped (no RST) for a while; the exec completes once.

    The 300 s run stays inside the SDK's default 600 s grace. env-agent's dial attempts grow to
    120 s each, so the path may need one more attempt after the DROP ends.
    """
    box = make_env()
    client = await open_client(box, f"s-c3-{seconds}")
    rid = f"c3-{seconds}"
    job = asyncio.create_task(client.exec(rid, lane.counted(rid, "sleep 3; seq 1 2000")))
    await lane.off(box.wait, f"[ -s /work/{rid}.count ]", 30, "job start")
    rule = f"OUTPUT -d {await lane.off(box.relay_ip)} -j DROP"

    await lane.off(box.sh, f"iptables -A {rule}")
    try:
        await asyncio.sleep(seconds)  # the fault's duration is what is under test
        assert not job.done(), "exec finished through a blackhole"
    finally:
        await lane.off(box.sh, f"iptables -D {rule}")

    outcome = await asyncio.wait_for(job, 180 + seconds)
    assert (outcome.exit_code, outcome.stdout) == (0, _lines(2000))
    assert await lane.off(box.count, rid) == 1
    if seconds >= 60:
        assert client.disconnects, "a 60 s blackhole must have taken the path down"


async def test_full_partition_then_resume(
    lane: Any, relay: Any, make_env: Any, open_client: Any
) -> None:
    """Case 14: env-agent and client lose the relay at the same instant, then both come back.

    One DROP rule in the relay's own network namespace cuts both peers at once, without RST
    and without touching the relay process. 60 s is past every liveness verdict on both hops.
    """
    box = make_env()
    client = await open_client(box, "s-c14")
    job = asyncio.create_task(client.exec("c14", lane.counted("c14", "sleep 3; seq 1 2000")))
    await lane.off(box.wait, "[ -s /work/c14.count ]", 30, "job start")
    hop = f"ss -Htn state established dst {await lane.off(box.relay_ip)} dport = :{relay.port}"
    before = await lane.off(box.sh, hop)
    assert before.strip(), "env-agent has no connection to the relay"

    await lane.off(relay.partition, True)
    try:
        await asyncio.sleep(60)  # the fault's duration is what is under test
        assert not job.done(), "exec finished through a full partition"
    finally:
        await lane.off(relay.partition, False)

    outcome = await asyncio.wait_for(job, 300)
    assert (outcome.exit_code, outcome.stdout) == (0, _lines(2000))
    assert await lane.off(box.count, "c14") == 1
    assert client.disconnects, "the client never saw the partition"
    after = await lane.off(box.sh, hop)
    assert after.strip() and after != before, "env-agent kept its old hop through the partition"


LOSSY_SIZE = 256 << 10
# Combined, the env's egress (which carries the download) runs at about 1 KB/s: TCP at a 2 s RTT and
# 30% loss, with retransmission backoff. 256 KiB cannot cross that in any reasonable time, whatever
# the protocol does, so the combined download moves 32 KiB; the upload keeps 256 KiB.
COMBINED_DOWN_SIZE = 32 << 10


@pytest.mark.parametrize("netem", ["loss 30%", "delay 2000ms", "loss 30% delay 2000ms"])
async def test_transfers_survive_loss_and_delay(
    lane: Any, make_env: Any, open_client: Any, netem: str
) -> None:
    """Case 4: loss and delay on the env's egress during a write and a read.

    The design's 100 MB is impractical here: 30% loss leaves TCP a few KiB/s, so each direction
    moves 256 KiB. The halves run alone as well as combined, which tells the two causes apart.
    """
    box = make_env()
    client = await open_client(box, "s-c4")
    payload = os.urandom(LOSSY_SIZE)
    combined = "loss" in netem and "delay" in netem
    down_size = COMBINED_DOWN_SIZE if combined else LOSSY_SIZE
    # Each false liveness verdict on this path costs a reconnect of one to two minutes (Docker
    # Desktop's userspace TCP proxy retransmits slowly under loss), and a run can see two or three.
    wait_s = 900 if combined else 600
    await lane.off(box.sh, f"head -c {down_size} /dev/urandom > /work/c4-down.bin")
    expected_down = await _sha256_in(lane, box, "/work/c4-down.bin")

    await lane.off(box.sh, f"tc qdisc add dev eth0 root netem {netem}")
    try:
        await asyncio.wait_for(client.write_file("c4-up", "/work/c4-up.bin", payload), wait_s)
        down = await asyncio.wait_for(client.read_file("c4-down", "/work/c4-down.bin"), wait_s)
    finally:
        await lane.off(box.sh, "tc qdisc del dev eth0 root")

    assert await _sha256_in(lane, box, "/work/c4-up.bin") == hashlib.sha256(payload).hexdigest()
    assert hashlib.sha256(down).hexdigest() == expected_down
