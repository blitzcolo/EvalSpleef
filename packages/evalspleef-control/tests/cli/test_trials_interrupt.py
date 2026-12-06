"""`trials pause` / `trials resume --to running`: how the CLI reads the batch process's answer."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from evalspleef.control.cli.errors import DomainError
from evalspleef.control.cli.trials import Request, _await_reply
from evalspleef.control.events import JsonlEventStore
from evalspleef.core.events import EventEnvelope, EventType, new_event_id

BATCH = "2026-11-b1"
TRIAL = "logic-001.fake-ref-agent.terminus.e1.t01"


def event(trial_id: str, payload: dict[str, Any]) -> EventEnvelope:
    return EventEnvelope(
        event_id=new_event_id(),
        ts="2026-12-06T00:00:00Z",
        batch_id=BATCH,
        type=EventType.INCIDENT_OPENED,
        actor="trial-runner",
        trial_id=trial_id,
        payload=payload,
    )


async def test_the_answer_is_the_trials_own_transition_after_the_request(tmp_path: Path) -> None:
    events = JsonlEventStore(tmp_path, fsync=False)
    ctx: Any = SimpleNamespace(events=events)
    stale = {"transition": {"event": "pause", "from": "running", "to": "paused_manual"}}
    await events.append(event(TRIAL, stale))  # before the request: not the answer
    asked = await events.append(event(TRIAL, {"kind": "pause_requested"}))
    request = Request(BATCH, TRIAL, "pause", "pause_refused", wait_s=10)

    waiting = asyncio.ensure_future(_await_reply(ctx, request, asked))
    await events.append(event("other.trial", stale))
    answer = {**stale, "resume_by": "2026-12-06T00:30:00Z"}
    await events.append(event(TRIAL, answer))

    reply = await asyncio.wait_for(waiting, timeout=10)
    assert reply.payload["resume_by"] == "2026-12-06T00:30:00Z"
    await events.close()


async def test_a_refusal_is_the_commands_error(tmp_path: Path) -> None:
    events = JsonlEventStore(tmp_path, fsync=False)
    ctx: Any = SimpleNamespace(events=events)
    asked = await events.append(event(TRIAL, {"kind": "pause_requested"}))
    refused = {"kind": "pause_refused", "message": "the gateway cannot extend the trial key"}
    await events.append(event(TRIAL, refused))

    with pytest.raises(DomainError, match="cannot extend the trial key"):
        await _await_reply(ctx, Request(BATCH, TRIAL, "pause", "pause_refused", 10), asked)
    await events.close()


async def test_no_answer_within_the_wait_is_the_commands_error(tmp_path: Path) -> None:
    events = JsonlEventStore(tmp_path, fsync=False)
    ctx: Any = SimpleNamespace(events=events)
    asked = await events.append(event(TRIAL, {"kind": "resume_requested", "to": "running"}))

    # Time is the behaviour here: the command gives up after its wait.
    with pytest.raises(DomainError, match=r"no reply from the batch process within 0\.2 s"):
        await _await_reply(ctx, Request(BATCH, TRIAL, "resume_running", None, 0.2), asked)
    await events.close()
