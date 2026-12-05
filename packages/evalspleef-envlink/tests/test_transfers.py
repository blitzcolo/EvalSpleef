"""Transfers and ordering: resumable writes, verified reads, and frames that must not be
delivered out of order. The env-agent's answers are tampered with through its test hooks.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from envlink_fakes_agent import Job

from evalspleef.envlink import EnvRequestError, SessionLost, frames

TIMEOUT = 10.0
PAYLOAD = bytes(range(256)) * 500  # 128000 bytes: several data frames and several windows of life


def guest_root(tmp_path: Path) -> Path:
    root = tmp_path / "guest"
    (root / "workspace").mkdir(parents=True)
    return root


async def test_write_then_read_round_trip(harness, tmp_path: Path) -> None:
    client, _agent = await harness.connected(root=guest_root(tmp_path))
    await asyncio.wait_for(
        client.write_file("r-1", "/workspace/a.bin", PAYLOAD, mode=0o640), TIMEOUT
    )
    assert (tmp_path / "guest" / "workspace" / "a.bin").read_bytes() == PAYLOAD
    read_back = await asyncio.wait_for(client.read_file("r-2", "/workspace/a.bin"), TIMEOUT)
    assert read_back == PAYLOAD


async def test_write_resumes_from_the_bytes_on_disk(harness, tmp_path: Path) -> None:
    client, agent = await harness.connected(root=guest_root(tmp_path))
    agent.drop_after_bytes = 20000
    await asyncio.wait_for(client.write_file("r-1", "/workspace/a.bin", PAYLOAD), TIMEOUT)
    upload = agent.uploads["r-1"]
    # Nothing was written twice and nothing was lost: exactly the payload, once.
    assert bytes(upload.data) == PAYLOAD
    assert len(agent.resumed_log) >= 2
    assert agent.resumed_log[-1]["reset"] is False
    assert (tmp_path / "guest" / "workspace" / "a.bin").read_bytes() == PAYLOAD


async def test_write_resumes_across_an_agent_restart(harness, tmp_path: Path) -> None:
    # Large enough that the client is still sending data when the new process takes over.
    payload = PAYLOAD * 256
    client, agent = await harness.connected(root=guest_root(tmp_path))
    agent.restart_after_bytes = 20000
    await asyncio.wait_for(client.write_file("r-1", "/workspace/a.bin", payload), TIMEOUT)
    assert bytes(agent.uploads["r-1"].data) == payload
    assert agent.resumed_log[-1]["reset"] is True
    assert (tmp_path / "guest" / "workspace" / "a.bin").read_bytes() == payload


async def test_a_foreign_temporary_prefix_is_aborted_and_restarted(harness, tmp_path: Path) -> None:
    from envlink_fakes_agent import Upload
    from envlink_fakes_support import sha256

    client, agent = await harness.connected(root=guest_root(tmp_path))
    agent.uploads["r-1"] = Upload(
        path="/workspace/a.bin",
        expected_sha256=sha256(b"foreign"),
        expected_size=7,
        mode=None,
        data=bytearray(b"foreign"),
    )
    data = b"hello world"
    await asyncio.wait_for(client.write_file("r-1", "/workspace/a.bin", data), TIMEOUT)
    assert "r-1" not in agent.uploads  # aborted
    assert agent.uploads["r-1.1"].committed
    assert (tmp_path / "guest" / "workspace" / "a.bin").read_bytes() == data


async def test_a_read_with_a_wrong_hash_is_not_returned(harness, tmp_path: Path) -> None:
    root = guest_root(tmp_path)
    (root / "workspace" / "a.bin").write_bytes(PAYLOAD)
    client, agent = await harness.connected(root=root)
    agent.fget_hash_override = "00" * 32
    with pytest.raises(EnvRequestError) as caught:
        await asyncio.wait_for(client.read_file("r-1", "/workspace/a.bin"), TIMEOUT)
    assert caught.value.code == "hash_mismatch"


async def test_output_beyond_the_job_length_voids_the_session(harness) -> None:
    async def run(job: Job) -> None:
        job.out = b"abc"  # the recorded end_off.out is 3

    async def overshoot(agent, header) -> bool:
        # The env sends 6 bytes where its own job record declares 3.
        await agent.send_raw({"t": "data", "ch": "out", "rid": header["rid"], "off": 0}, b"abcdef")
        return True

    client, agent = await harness.connected(runner=run)
    agent.read_hook = overshoot
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(client.exec("r-1", "make"), TIMEOUT)
    assert caught.value.reason == "causality"


async def test_replayed_bytes_that_differ_void_the_session(harness) -> None:
    async def run(job: Job) -> None:
        job.out = b"abcdef"

    async def rewrite(agent, header) -> bool:
        await agent.send_raw({"t": "data", "ch": "out", "rid": header["rid"], "off": 0}, b"abc")
        # An overlapping replay that rewrites bytes we already hold.
        await agent.send_raw({"t": "data", "ch": "out", "rid": header["rid"], "off": 1}, b"ZZ")
        return True

    client, agent = await harness.connected(runner=run)
    agent.read_hook = rewrite
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(client.exec("r-1", "make"), TIMEOUT)
    assert caught.value.reason == "causality"


async def test_an_out_of_order_control_frame_is_not_delivered(harness) -> None:
    gate = asyncio.Event()

    async def gated(job: Job) -> None:
        job.out = b"right"
        await gate.wait()

    client, agent = await harness.connected(runner=gated)
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    # A job event two sequence numbers ahead: the receiver must hold it, not deliver it.
    await agent.send_raw(
        {
            "t": "ctl",
            "seq": agent.sent_seq + 2,
            "ack": 1,
            "k": "job",
            "rid": "r-1",
            "state": "exited",
            "exit_code": 7,
            "duration_s": 0.1,
            "end_off": {"out": 0, "err": 0},
            "truncated": False,
            "state_rev": agent.state_rev,
        }
    )
    gate.set()
    result = await asyncio.wait_for(running, TIMEOUT)
    assert result.exit_code == 0
    assert result.stdout == b"right"


async def test_a_malformed_inner_frame_voids_the_session(harness) -> None:
    client, agent = await harness.connected()
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    sub = next(iter(harness.relay.subs.values()))
    await sub.ws.send_bytes(frames.encode({"t": "fwd", "env_id": harness.env_id}, b"\x00\x05{"))
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(running, TIMEOUT)
    assert caught.value.reason == "protocol"


async def test_an_oversized_hop_frame_drops_the_connection(harness) -> None:
    async def run(job: Job) -> None:
        job.out = b"still alive"

    client, _agent = await harness.connected(runner=run)
    sub = next(iter(harness.relay.subs.values()))
    oversized = frames.encode({"t": "fwd", "env_id": harness.env_id}, b"x" * 40000, limit=100000)
    await sub.ws.send_bytes(oversized)
    await harness.relay.watch.until(lambda: harness.relay.client_hellos == 2)
    result = await asyncio.wait_for(client.exec("r-1", "make"), TIMEOUT)
    assert result.stdout == b"still alive"
