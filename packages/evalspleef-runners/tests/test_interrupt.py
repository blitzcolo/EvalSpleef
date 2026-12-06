"""Manual interrupt of the three runner kinds: between steps, SIGSTOP/SIGCONT, active deadlines."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from fastapi.responses import Response

from evalspleef.runners.inspect_runner import InspectRunner
from evalspleef.runners.native_shell import CodexCliRunner
from evalspleef.spi.runner import StopReason
from evalspleef.spi.sandbox import ExecResult, Sandbox
from evalspleef.testing.clock import FakeClock
from evalspleef.testing.fake_openai import FakeOpenAIServer
from evalspleef.testing.mock_sandbox import MockSandbox

from .conftest import make_budget
from .test_unified import make_runner, start_runner, tool_call


async def until(condition: Any, timeout_s: float = 10.0) -> None:
    """Await a test-visible condition without sleeping on a schedule."""

    async def poll() -> None:
        while not condition():  # noqa: ASYNC110 - test-side condition, no event to subscribe
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout=timeout_s)


class GatedServer(FakeOpenAIServer):
    """Holds the second model call until the test lets it answer."""

    def __init__(self) -> None:
        super().__init__(model="ep_test", parallel_tool_calls=True)
        self.second_in_flight = asyncio.Event()
        self.third_in_flight = asyncio.Event()
        self.gate = asyncio.Event()
        self.calls = 0

    async def _chat(self, request: Request) -> Response:
        self.calls += 1
        if self.calls == 2:
            self.second_in_flight.set()
            await self.gate.wait()
        if self.calls == 3:
            self.third_in_flight.set()
        return await super()._chat(request)


async def test_unified_pauses_between_steps_and_excludes_the_hold_from_its_deadline(
    sandbox: MockSandbox, tmp_path: Path
) -> None:
    budget = make_budget()
    clock = FakeClock(start=1000.0)
    with GatedServer() as server:
        server.queue_reply(
            tool_calls=(tool_call("call_1", "write", {"path": "a.txt", "content": "one"}),),
            finish_reason="tool_calls",
        )
        server.queue_reply(
            tool_calls=(tool_call("call_2", "write", {"path": "b.txt", "content": "two"}),),
            finish_reason="tool_calls",
        )
        server.queue_reply(content="done")
        runner = make_runner(server, tmp_path, sandbox=sandbox, budget=budget, clock=clock)
        await start_runner(runner, server, sandbox, budget)
        turn_task = asyncio.ensure_future(runner.send("go", deadline_s=60))

        await asyncio.wait_for(server.second_in_flight.wait(), timeout=10)
        assert runner.supports_interrupt
        await runner.interrupt()
        server.gate.set()
        # While the loop is held, the next model call never starts; the wait is bounded by
        # the event that would fire if it did.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(server.third_in_flight.wait(), timeout=0.5)
        assert server.calls == 2

        clock.advance(5000)  # longer than the whole deadline, all of it suspended
        await runner.resume()
        turn = await asyncio.wait_for(turn_task, timeout=10)

        assert turn.stop_reason is StopReason.COMPLETED
        assert server.calls == 3
        assert turn.duration_s < 60
        await runner.stop()


class RecordingSandbox(Sandbox):
    """Answers the native CLI's execs itself and records every command it was given."""

    def __init__(self) -> None:
        self.id = "recording"
        self.commands: list[str] = []
        self.turn_started = asyncio.Event()
        self.release_turn = asyncio.Event()

    async def exec(self, cmd: Any, **kwargs: Any) -> ExecResult:
        text = cmd if isinstance(cmd, str) else " ".join(str(part) for part in cmd)
        self.commands.append(text)
        if not isinstance(cmd, str):
            self.turn_started.set()
            await self.release_turn.wait()
            return ExecResult(0, b"turn ok", b"", False, 0.0)
        if "echo $!" in text:
            return ExecResult(0, b"4242\n", b"", False, 0.0)
        return ExecResult(0, b"", b"", False, 0.0)

    async def upload(self, local: Path, remote: str, *, read_only: bool = False) -> None:
        return None

    async def download(self, remote: str, local: Path, *, max_bytes: int | None = None) -> None:
        raise NotImplementedError

    async def destroy(self) -> None:
        return None


async def test_native_stops_the_cli_group_and_resumes_without_spending_the_deadline() -> None:
    clock = FakeClock(start=500.0)
    sandbox = RecordingSandbox()
    runner = CodexCliRunner(clock=clock)
    await runner.start(
        sandbox,
        gateway_url="http://gw.test/v1",
        trial_key="k",
        model_alias="ep_x",
        instruction="task",
        budget=make_budget(),
    )
    turn_task = asyncio.ensure_future(runner.send("go", deadline_s=50))
    await asyncio.wait_for(sandbox.turn_started.wait(), timeout=10)

    await runner.interrupt()
    stopped = [c for c in sandbox.commands if "STOP" in c]
    assert stopped and 'kill -STOP -"4242"' in stopped[-1]
    assert "pkill -STOP" in stopped[-1]

    clock.advance(1000)  # suspended well past the deadline
    await runner.resume()
    assert any("pkill -CONT" in c for c in sandbox.commands)
    sandbox.release_turn.set()
    turn = await asyncio.wait_for(turn_task, timeout=10)

    assert turn.stop_reason is StopReason.COMPLETED
    assert turn.duration_s < 50
    await runner.stop()


async def test_inspect_stops_and_continues_its_process_group(tmp_path: Path) -> None:
    stub = tmp_path / "inspect-stub"
    stub.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    stub.chmod(0o755)
    clock = FakeClock(start=0.0)
    runner = InspectRunner(clock=clock, executable=str(stub))
    await runner.start(
        RecordingSandbox(),
        gateway_url="http://gw.test/v1",
        trial_key="k",
        model_alias="ep_x",
        instruction="task",
        budget=make_budget(),
    )
    turn_task = asyncio.ensure_future(runner.send("go", deadline_s=60))
    await until(lambda: runner._proc is not None)
    proc = runner._proc
    assert proc is not None

    await runner.interrupt()
    state = await _process_state(proc.pid)
    assert state.startswith("T"), state

    clock.advance(1000)
    await runner.resume()
    proc.kill()  # end the stub; the turn reports the crash, its duration excludes the hold
    turn = await asyncio.wait_for(turn_task, timeout=10)
    assert turn.duration_s < 60


async def _process_state(pid: int) -> str:
    proc = await asyncio.create_subprocess_exec(
        "ps", "-o", "stat=", "-p", str(pid), stdout=asyncio.subprocess.PIPE
    )
    stdout, _ = await proc.communicate()
    return stdout.decode().strip()


def test_testing_fakes_record_the_interrupt() -> None:
    from evalspleef.testing.scripted_runner import ScriptedRunner

    runner = ScriptedRunner([])
    assert runner.supports_interrupt

    async def drive() -> None:
        await runner.interrupt()
        assert runner.suspended and runner.interrupts == 1
        await runner.resume()
        assert not runner.suspended and runner.resumes == 1

    asyncio.run(drive())
