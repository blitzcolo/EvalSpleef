"""A human interrupt of a running trial and its resume (PRD B.2 running <-> paused_manual, P5).

Requests are appended to the event log as ``spleef trials pause`` / ``trials resume`` append
them; the runner, which holds the sandbox and the agent session, makes the transitions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from evalspleef.control.batch.operations import OperationRefused, TrialOperations
from evalspleef.control.store import TrialRepository, TrialRow
from evalspleef.control.store.db import Database
from evalspleef.control.store.repos import GradeRepository
from evalspleef.control.trial.resume import ManualDecision
from evalspleef.control.trial.testing import make_result
from evalspleef.core.events import EventEnvelope, EventType, new_event_id

from .conftest import BATCH, TRIAL_ID, assert_legal_transitions
from .test_operations import NOW, db, lease_events

__all__ = ["db"]

WINDOW_S = 1800


async def ask(h: Any, kind: str, **extra: str) -> None:
    """Append a request the way the CLI does: an operator's ``incident.opened``."""
    await h.events.append(
        EventEnvelope(
            event_id=new_event_id(),
            ts="2026-11-07T00:00:00Z",
            batch_id=BATCH,
            type=EventType.INCIDENT_OPENED,
            actor="operator",
            trial_id=TRIAL_ID,
            payload={"kind": kind, "reviewer": "alice", "reason": "look at the screen", **extra},
        )
    )


async def appended(h: Any, matches: Callable[[EventEnvelope], bool]) -> EventEnvelope:
    """The first event of the log that ``matches``, waiting for it to be appended."""

    async def scan() -> EventEnvelope:
        async for event in h.events.subscribe(BATCH, wait_s=30):
            if matches(event):
                return event
        raise AssertionError("the awaited event was never appended")

    return await asyncio.wait_for(scan(), timeout=10)


def transition(name: str) -> Callable[[EventEnvelope], bool]:
    return lambda event: (event.payload.get("transition") or {}).get("event") == name


def kind(name: str) -> Callable[[EventEnvelope], bool]:
    return lambda event: event.payload.get("kind") == name


def extensible(h: Any) -> list[int]:
    """Give the harness a carrier that can extend the agent lease; the seconds asked."""
    asked: list[int] = []

    async def extend(seconds: int) -> float:
        asked.append(seconds)
        return 0.0

    h.leases.extend_agent = extend
    return asked


async def test_a_pause_holds_the_turn_and_a_resume_continues_it_on_the_same_sandbox(
    harness_factory: Any, rnd: Any
) -> None:
    hold = asyncio.Event()
    h = await harness_factory(rounds=[rnd(hold=hold)], observations=[make_result()])
    asked = extensible(h)
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(h.scripted.turn_started.wait(), timeout=10)
    key_id = h.gateway.key("tk_1").key_id
    issued = h.gateway.key(key_id).expires_at

    await ask(h, "pause_requested")
    paused = await appended(h, transition("pause"))
    assert h.scripted.suspended
    await ask(h, "resume_requested", to="running")
    resumed = await appended(h, transition("resume_running"))
    hold.set()
    outcome = await asyncio.wait_for(task, timeout=10)

    assert outcome.status == "scored"
    assert (paused.actor, paused.payload["kind"], paused.payload["window_s"]) == (
        "operator",
        "manual_interrupt",
        WINDOW_S,
    )
    assert paused.payload["transition"] == {
        "event": "pause",
        "from": "running",
        "to": "paused_manual",
    }
    assert (resumed.actor, resumed.payload["kind"], resumed.payload["reviewer"]) == (
        "operator",
        "manual_resume",
        "alice",
    )
    assert (h.scripted.interrupts, h.scripted.resumes) == (1, 1)
    assert asked == [WINDOW_S]
    assert h.gateway.key(key_id).expires_at > issued
    agents = [box for box in h.sandboxes() if box.spec.role == "agent"]
    assert agents == [h.first_lease.sandbox]  # the same agent sandbox throughout
    assert_legal_transitions(await h.log())


async def test_held_time_is_not_wall_clock_budget(
    harness_factory: Any, rnd: Any, clock: Any
) -> None:
    hold = asyncio.Event()
    h = await harness_factory(
        rounds=[rnd(hold=hold, duration_s=30.0)],
        observations=[make_result()],
        budget={"max_wall_clock_s": 600},
    )
    extensible(h)
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(h.scripted.turn_started.wait(), timeout=10)

    await ask(h, "pause_requested")
    await appended(h, transition("pause"))
    clock.advance(1000)  # longer than the whole budget, inside the window
    await ask(h, "resume_requested", to="running")
    await appended(h, transition("resume_running"))
    hold.set()
    outcome = await asyncio.wait_for(task, timeout=10)

    (step,) = await h.of_type("agent.step")
    assert step.payload["stop_reason"] == "completed"
    assert outcome.status == "scored"
    assert outcome.record is not None
    assert outcome.record["extensions"]["flow"]["usage"]["wall_clock_s"] < 600


async def test_an_interrupt_left_past_its_window_invalidates_the_trial(
    harness_factory: Any, rnd: Any, clock: Any
) -> None:
    hold = asyncio.Event()
    h = await harness_factory(rounds=[rnd(hold=hold)], observations=[make_result()])
    extensible(h)
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(h.scripted.turn_started.wait(), timeout=10)

    await ask(h, "pause_requested")
    await appended(h, transition("pause"))
    await asyncio.wait_for(clock.sleepers(1), timeout=10)  # the window's timer is armed
    clock.advance(WINDOW_S)
    outcome = await asyncio.wait_for(task, timeout=10)

    assert outcome.status == "invalid"
    expired = [e for e in await h.log() if e.payload.get("kind") == "manual_timeout"]
    assert [e.payload["transition"]["to"] for e in expired] == ["invalid"]
    assert expired[-1].payload["code"] == "P5"
    assert assert_legal_transitions(await h.log())[-1][2] == "invalid"


async def test_a_pause_the_carrier_cannot_honour_is_refused_and_the_trial_runs_on(
    harness_factory: Any, rnd: Any
) -> None:
    hold = asyncio.Event()
    h = await harness_factory(rounds=[rnd(hold=hold)], observations=[make_result()])
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(h.scripted.turn_started.wait(), timeout=10)

    await ask(h, "pause_requested")
    refused = await appended(h, kind("pause_refused"))
    hold.set()
    outcome = await asyncio.wait_for(task, timeout=10)

    assert refused.payload["error"] == "PolicyNotEnforceable"
    assert "cannot extend the agent sandbox" in refused.payload["message"]
    assert outcome.status == "scored"
    assert h.scripted.interrupts == 0
    assert not [
        e for e in await h.log() if (e.payload.get("transition") or {}).get("event") == "pause"
    ]


async def test_the_cli_operations_ask_and_the_live_runner_answers(
    harness_factory: Any, rnd: Any, db: Database
) -> None:
    hold = asyncio.Event()
    h = await harness_factory(rounds=[rnd(hold=hold)], observations=[make_result()])
    extensible(h)
    for event in lease_events():
        await h.events.append(event)
    await TrialRepository(db).upsert(
        TrialRow(
            trial_id=TRIAL_ID,
            batch_id=BATCH,
            task_id="backend-001",
            model="demo-model",
            shell="scripted",
            state="running",
            validity="pending",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    owner = {"alive": False}

    async def owner_alive(batch_id: str) -> bool:
        return owner["alive"]

    ops = TrialOperations(
        events=h.events,
        trials=TrialRepository(db),
        grades=GradeRepository(db),
        now=lambda: NOW,
        owner_alive=owner_alive,
    )
    decision = ManualDecision("alice", "look at the screen")
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(h.scripted.turn_started.wait(), timeout=10)

    with pytest.raises(OperationRefused, match="no live batch process"):
        await ops.request_pause(BATCH, TRIAL_ID, decision)
    owner["alive"] = True
    with pytest.raises(OperationRefused, match="only a trial interrupted while running"):
        await ops.request_resume_running(BATCH, TRIAL_ID, decision)

    await ops.request_pause(BATCH, TRIAL_ID, decision)
    await appended(h, transition("pause"))
    await ops.request_resume_running(BATCH, TRIAL_ID, decision)
    await appended(h, transition("resume_running"))
    hold.set()
    outcome = await asyncio.wait_for(task, timeout=10)

    assert outcome.status == "scored"
    with pytest.raises(OperationRefused, match="only a running trial"):
        await ops.request_pause(BATCH, TRIAL_ID, decision)
