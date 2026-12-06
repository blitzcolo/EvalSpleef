"""Session behaviour against the in-process relay and env-agent: attach, resume, fencing,
causality, liveness and the grace period. Clocks are injected; no test sleeps.
"""

from __future__ import annotations

import asyncio
import struct

import pytest
from aiohttp.client_proto import ResponseHandler
from envlink_fakes_agent import Job

from evalspleef.envlink import SessionLost, frames
from evalspleef.envlink.ctl import ControlFlow
from evalspleef.envlink.link import attempt_budget
from evalspleef.envlink.liveness import MAX_PONG_TIMEOUT_S, PONG_TIMEOUT_S, widened
from evalspleef.envlink.sender import Sender
from evalspleef.envlink.session import handshake_timeout
from evalspleef.spi.errors import SandboxLost

TIMEOUT = 10.0


def scripted(exit_code: int = 0, out: bytes = b"out", err: bytes = b"err"):
    async def run(job: Job) -> None:
        job.exit_code = exit_code
        job.out = out
        job.err = err

    return run


async def test_exec_round_trip(harness) -> None:
    client, agent = await harness.connected(runner=scripted(exit_code=3, out=b"hello\n"))
    result = await asyncio.wait_for(client.exec("r-1", ["echo", "hi"]), TIMEOUT)
    assert result.exit_code == 3
    assert result.stdout == b"hello\n"
    assert result.stderr == b"err"
    assert agent.exec_starts == ["r-1"]
    assert agent.jobs["r-1"].request["argv"] == ["echo", "hi"]
    assert harness.relay.client_hellos == 1


async def test_attach_requires_the_pinned_root(harness) -> None:
    agent = harness.agent(runner=scripted())
    agent.start()
    await harness.relay.watch.until(lambda: harness.relay.env_online(harness.env_id))
    client = harness.client(ca_files=(harness.tls.other_ca_file,), attach_timeout_s=30)
    attaching = asyncio.create_task(client.attach())
    # Let the attach and its timer task register their clock sleep before time moves.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    harness.clock.advance(31)
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(attaching, TIMEOUT)
    assert caught.value.reason == "attach_timeout"
    assert harness.relay.client_hellos == 0  # the system roots would have accepted nothing here


async def test_rejected_attach_voids_the_session(harness) -> None:
    agent = harness.agent(runner=scripted())
    agent.start()
    agent.reject_next = "session_busy"
    await harness.relay.watch.until(lambda: harness.relay.env_online(harness.env_id))
    client = harness.client()
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(client.attach(), TIMEOUT)
    assert caught.value.reason == "rejected"


async def test_disconnect_replays_the_unanswered_result(harness) -> None:
    gate = asyncio.Event()

    async def gated(job: Job) -> None:
        job.out = b"finished while disconnected"
        await gate.wait()

    client, agent = await harness.connected(runner=gated)
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    await harness.relay.drop_clients()
    gate.set()
    result = await asyncio.wait_for(running, TIMEOUT)
    assert result.stdout == b"finished while disconnected"
    assert agent.exec_starts == ["r-1"]  # idempotent: the command ran once
    assert agent.resumed_log[-1]["reset"] is False
    assert len(client.disconnects) == 1
    assert harness.relay.client_hellos == 2


async def test_exec_runs_once_across_an_env_restart(harness) -> None:
    gate = asyncio.Event()

    async def gated(job: Job) -> None:
        job.out = b"after restart"
        await gate.wait()

    client, agent = await harness.connected(runner=gated)
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    await agent.restart()  # a new agent instance: the control flow resets
    await agent.watch.until(lambda: len(agent.ctl_log) >= 1)
    gate.set()
    result = await asyncio.wait_for(running, TIMEOUT)
    assert result.stdout == b"after restart"
    assert agent.exec_starts == ["r-1"]
    assert agent.resumed_log[-1]["reset"] is True


async def test_a_restarted_env_behind_the_active_path_is_resumed(harness) -> None:
    gate = asyncio.Event()

    async def gated(job: Job) -> None:
        job.out = b"after restart"
        await gate.wait()

    client, agent = await harness.connected(runner=gated)
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    resumes = len(agent.resumed_log)
    agent.restart_in_place()
    await harness.relay.announce_env_online(harness.env_id)  # no offline came before it
    await agent.watch.until(lambda: len(agent.resumed_log) > resumes)
    gate.set()
    result = await asyncio.wait_for(running, TIMEOUT)
    assert result.stdout == b"after restart"
    assert agent.exec_starts == ["r-1"]
    assert agent.resumed_log[-1]["reset"] is True


async def test_state_rev_regression_voids_the_session(harness) -> None:
    agent = harness.agent(runner=scripted())
    agent.state_rev_delta = 100  # the first attach reports a high state revision
    agent.start()
    await harness.relay.watch.until(lambda: harness.relay.env_online(harness.env_id))
    client = harness.client()
    await asyncio.wait_for(client.attach(), TIMEOUT)
    agent.state_rev_delta = 0  # after the reconnect the env reports less than we have seen
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    await harness.relay.drop_clients()
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(running, TIMEOUT)
    assert caught.value.reason == "causality"
    assert "state_rev" in caught.value.message


async def test_incarnation_change_voids_the_session(harness) -> None:
    client, agent = await harness.connected(runner=scripted())
    agent.incarnation = "ff" * 32
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    await harness.relay.drop_clients()
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(running, TIMEOUT)
    assert caught.value.reason == "incarnation_changed"


async def test_a_fenced_subscription_is_fatal(harness) -> None:
    first, agent = await harness.connected(runner=scripted())
    second = harness.client()
    await asyncio.wait_for(second.attach(), TIMEOUT)
    assert agent.epoch == 2  # the second attach fenced the first client
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(first.exec("r-1", "make"), TIMEOUT)
    assert caught.value.reason == "fenced"
    # A fenced SDK never re-subscribes on its own: two hellos, no third.
    assert harness.relay.client_hellos == 2
    result = await asyncio.wait_for(second.exec("r-2", "make"), TIMEOUT)
    assert result.exit_code == 0


async def test_an_unknown_job_voids_the_session(harness) -> None:
    gate = asyncio.Event()

    async def gated(job: Job) -> None:
        await gate.wait()

    client, agent = await harness.connected(runner=gated)
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    await agent.force_unknown("r-1")
    with pytest.raises(SessionLost) as caught:
        await asyncio.wait_for(running, TIMEOUT)
    assert caught.value.reason == "job_unknown"
    gate.set()


async def test_a_dead_hop_is_detected_and_replaced(harness) -> None:
    client, _agent = await harness.connected(runner=scripted())
    harness.relay.answer_pings = False
    for pings in (1, 2, 3):
        harness.clock.advance(10 if pings == 1 else 5)
        await harness.relay.watch.until(
            lambda expected=pings: harness.relay.client_pings == expected
        )
    harness.clock.advance(5)  # the third unanswered pong window declares the hop dead
    await harness.relay.watch.until(lambda: harness.relay.client_hellos == 2)
    harness.relay.answer_pings = True
    result = await asyncio.wait_for(client.exec("r-1", "make"), TIMEOUT)
    assert result.exit_code == 0


async def test_a_frame_arriving_slowly_is_life_not_silence(harness, monkeypatch) -> None:
    """Spec 4.5: bytes of a frame still in flight count as life, not only whole messages.

    The relay answers no ping and sends one 28 KiB frame in 2 KiB pieces, 3 s apart: about
    40 s without a complete message, while a byte arrives every 3 s. The hop must stay up.
    """
    client, _agent = await harness.connected(runner=scripted())
    harness.relay.answer_pings = False
    protocol = client._session._links[0]._ws._response.connection.protocol
    relay = harness.relay
    seen = [0]
    deliver = ResponseHandler.data_received

    def observed(handler: ResponseHandler, data: bytes) -> None:
        deliver(handler, data)
        if handler is protocol:
            seen[0] += len(data)
            relay.watch.notify()

    monkeypatch.setattr(ResponseHandler, "data_received", observed)
    inner = frames.encode({"t": "pong", "n": 0}, b"\xa5" * (28 << 10))
    wire = b"\x82\x7e" + struct.pack(">H", len(inner)) + inner  # unmasked binary frame
    pieces = [wire[i : i + 2048] for i in range(0, len(wire), 2048)]
    sent = 0
    for index, piece in enumerate(pieces):
        if index:
            harness.clock.advance(3)
        relay.write_raw_to_clients(piece)
        sent += len(piece)
        await relay.watch.until(lambda total=sent: seen[0] >= total or relay.client_hellos > 1)
        assert relay.client_hellos == 1, f"hop declared dead {3 * index} s into the frame"

    result = await asyncio.wait_for(client.exec("r-1", "make"), TIMEOUT)
    assert result.exit_code == 0
    assert harness.clock.now() - 1_000.0 >= 40
    assert harness.relay.client_pings == 0
    assert harness.relay.client_hellos == 1


async def test_a_disconnect_beyond_the_grace_period_is_sandbox_lost(harness) -> None:
    client, agent = await harness.connected(runner=scripted())
    running = asyncio.create_task(client.exec("r-1", "make"))
    await agent.watch.until(lambda: agent.exec_starts == ["r-1"])
    await harness.relay.stop()  # the relay vanishes: no path can come back
    harness.clock.advance(601)
    with pytest.raises(SandboxLost) as caught:
        await asyncio.wait_for(running, TIMEOUT)
    assert isinstance(caught.value, SessionLost)
    assert caught.value.reason == "grace_exceeded"


class _Link:
    def __init__(self, *, alive: bool) -> None:
        self.alive = alive
        self.attempts = 0
        self.sent: list[bytes] = []

    async def send_inner(self, payload: bytes) -> None:
        self.attempts += 1
        if self.attempts > 100:
            raise RuntimeError("the sender keeps retrying a dead link without yielding")
        if not self.alive:
            raise ConnectionError("closed")
        self.sent.append(payload)


async def test_a_send_on_a_dead_link_waits_for_the_session_to_switch_paths() -> None:
    dead, live = _Link(alive=False), _Link(alive=True)
    current = [dead]
    ready = asyncio.Event()
    ready.set()
    sender = Sender(ControlFlow(), active=lambda: current[0], ready=ready, lost=lambda: None)  # type: ignore[arg-type,return-value]

    def path_switched() -> None:
        # What the session's pump does once it has seen the dead link go down and resumed.
        current[0] = live
        ready.set()

    asyncio.get_running_loop().call_soon(path_switched)
    header = {"t": "data", "ch": "fput", "rid": "r-1", "off": 0}
    await asyncio.wait_for(sender.send_data(header, b"x"), TIMEOUT)
    await asyncio.wait_for(sender.request({"k": "fstat", "rid": "r-2", "path": "/"}), TIMEOUT)
    assert dead.attempts == 1
    assert len(live.sent) == 2


def test_the_attempt_budget_grows_after_failures_and_stops_at_30_s() -> None:
    # A path with a 2 s one-way delay needs about 8 s for TCP, TLS and the handshake.
    assert [attempt_budget(n) for n in range(7)] == [6.0, 12.0, 24.0, 48.0, 96.0, 120.0, 120.0]
    assert attempt_budget(10_000) == 120.0


def test_the_handshake_budget_doubles_after_each_timeout_up_to_120_s() -> None:
    assert [handshake_timeout(20.0, n) for n in range(5)] == [20.0, 40.0, 80.0, 120.0, 120.0]
    assert handshake_timeout(20.0, 10_000) == 120.0
    assert handshake_timeout(300.0, 3) == 300.0  # a configured budget above the cap is kept


def test_a_hop_declared_dead_widens_the_next_pong_window() -> None:
    assert widened(PONG_TIMEOUT_S, declared_dead=True) == 4 * PONG_TIMEOUT_S
    assert widened(4 * PONG_TIMEOUT_S, declared_dead=True) == MAX_PONG_TIMEOUT_S
    assert widened(MAX_PONG_TIMEOUT_S, declared_dead=True) == MAX_PONG_TIMEOUT_S
    assert widened(MAX_PONG_TIMEOUT_S, declared_dead=False) == PONG_TIMEOUT_S


@pytest.mark.parametrize(
    ("reason", "pong_s"), [(b"dead", 4 * PONG_TIMEOUT_S), (b"dropped", PONG_TIMEOUT_S)]
)
async def test_the_relays_liveness_verdict_widens_the_next_hop(
    harness, reason: bytes, pong_s: float
) -> None:
    client, _agent = await harness.connected(runner=scripted())
    await harness.relay.drop_clients(reason)
    await harness.relay.watch.until(lambda: harness.relay.client_hellos == 2)
    assert [link.pong_timeout_s for link in client._session._links] == [pong_s]
