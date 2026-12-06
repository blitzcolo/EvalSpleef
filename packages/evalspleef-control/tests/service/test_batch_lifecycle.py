"""Batch lifecycle events, the batch owner lease and the abort of a batch whose process died."""

from __future__ import annotations

import asyncio

import pytest

from evalspleef.control.events import replay_trial_machine
from evalspleef.control.probes.clock import iso_utc
from evalspleef.control.service import ALERT_STREAM, AlertKind, BatchOwner, BatchOwnershipLost
from evalspleef.control.service.batch_owner import owner_lease_name
from evalspleef.control.service.leader import LeaderLease
from evalspleef.control.store.rows import TrialRow
from evalspleef.core.events import EventType

from .conftest import BATCH, ServiceWorld

OWNER = "batch-host:4242"
TTL_S = 30.0

#: Trial index -> the machine events its dead run had already recorded.
TRIAL_HISTORIES: dict[str, tuple[str, ...]] = {
    "t01": (),
    "t02": ("lease", "start"),
    "t03": ("lease", "start", "stop"),
    "t04": ("lease", "start", "stop", "finish", "score"),
    "t05": ("lease", "start", "pause"),
}


def trial_id(index: str) -> str:
    return f"web-001.alpha.terminus.e1.{index}"


async def trials_of_the_run(world: ServiceWorld) -> None:
    """Trial rows and transition events as the run left them; rows mirror the log."""
    for index, history in TRIAL_HISTORIES.items():
        for event in history:
            await world.append(
                EventType.INCIDENT_OPENED, {"transition": event}, trial_id=trial_id(index)
            )
        log = await world.events.read(BATCH, trial_id=trial_id(index))
        state = replay_trial_machine(log, trial_id=trial_id(index)).state
        now = iso_utc(world.clock.now())
        await world.stores.trials.upsert(
            TrialRow(
                trial_id=trial_id(index),
                batch_id=BATCH,
                task_id="web-001",
                model="alpha",
                shell="terminus",
                state=str(state),
                validity="pending",
                created_at=now,
                updated_at=now,
            )
        )


async def trial_states(world: ServiceWorld) -> dict[str, tuple[str, str]]:
    """Per trial: (row state, state replayed from the log)."""
    states = {}
    for index in TRIAL_HISTORIES:
        row = await world.stores.trials.get(BATCH, trial_id(index))
        assert row is not None
        log = await world.events.read(BATCH, trial_id=trial_id(index))
        replayed = replay_trial_machine(log, trial_id=trial_id(index)).state
        states[index] = (row.state, str(replayed))
    return states


def owner_lease(world: ServiceWorld, holder: str = OWNER) -> LeaderLease:
    return LeaderLease(
        world.db, holder=holder, clock=world.clock, ttl_s=TTL_S, name=owner_lease_name(BATCH)
    )


async def running_batch(world: ServiceWorld) -> None:
    """A batch process that took its owner lease, moved to Running, and then stopped renewing."""
    assert await owner_lease(world).claim()
    await world.move("draft", "frozen")
    await world.move("frozen", "running", ["ep_alpha"])
    await world.duties.project()


async def batch_state(world: ServiceWorld) -> str | None:
    row = await world.stores.batches.get(BATCH)
    return row.state if row is not None else None


async def test_moves_and_alerts_use_their_dedicated_event_types(world: ServiceWorld) -> None:
    await world.move("draft", "frozen")
    await world.append(EventType.BUDGET_THRESHOLD, {"dimension": "batch_usd", "threshold": 1.0})
    await world.duties.project()

    (move, _) = await world.events.read(BATCH)
    assert (move.type, move.payload["to_state"]) == (EventType.BATCH_TRANSITIONED, "frozen")
    assert [e.type for e in await world.events.read(ALERT_STREAM)] == [EventType.ALERT_RAISED]
    assert [a.kind for a in await world.alerts()] == [AlertKind.QUOTA_EXCEEDED]


async def test_legacy_incident_encodings_still_project_and_deduplicate(
    world: ServiceWorld,
) -> None:
    for from_state, to_state in (("draft", "frozen"), ("frozen", "running")):
        await world.append(
            EventType.INCIDENT_OPENED,
            {"kind": "batch_transition", "from_state": from_state, "to_state": to_state},
        )
    key = f"{AlertKind.QUOTA_EXCEEDED}:{BATCH}:batch_usd"
    await world.append(
        EventType.INCIDENT_OPENED,
        {"kind": "alert", "alert": "quota_exceeded", "key": key, "subject": BATCH},
        batch_id=ALERT_STREAM,
    )
    await world.append(EventType.BUDGET_THRESHOLD, {"dimension": "batch_usd", "threshold": 1.0})

    await world.duties.on_leadership()
    await world.duties.project()

    assert await batch_state(world) == "running"
    assert [(a.kind, a.key) for a in await world.alerts()] == [(AlertKind.QUOTA_EXCEEDED, key)]


async def test_a_running_batch_whose_owner_lease_lapsed_is_aborted_once(
    world: ServiceWorld,
) -> None:
    await running_batch(world)

    world.clock.advance(TTL_S - 1)
    await world.duties.abort_dead()
    assert await batch_state(world) == "running"

    world.clock.advance(1)
    await world.duties.abort_dead()
    await world.duties.abort_dead()

    aborts = [e for e in await world.events.read(BATCH) if e.payload.get("to_state") == "aborted"]
    assert [(e.type, e.payload["from_state"], e.payload["owner"]) for e in aborts] == [
        (EventType.BATCH_TRANSITIONED, "running", OWNER)
    ]
    assert aborts[0].payload["reason"] == "owner_lease_expired"
    assert await batch_state(world) == "aborted"
    assert [(a.kind, a.subject) for a in await world.alerts()] == [(AlertKind.BATCH_ABORTED, BATCH)]


async def test_an_aborted_run_leaves_no_trial_unfinished(world: ServiceWorld) -> None:
    await running_batch(world)
    await trials_of_the_run(world)

    world.clock.advance(TTL_S)
    await world.duties.abort_dead()
    await world.duties.abort_dead()

    assert await trial_states(world) == {
        "t01": ("invalid", "invalid"),
        "t02": ("invalid", "invalid"),
        "t03": ("invalid", "invalid"),
        "t04": ("scored", "scored"),
        "t05": ("paused_manual", "paused_manual"),
    }
    closing = [
        (e.trial_id, e.type, e.payload["transition"]["event"])
        for e in await world.events.read(BATCH)
        if e.payload.get("kind") == "batch_aborted"
    ]
    assert closing == [
        (trial_id("t01"), EventType.TRIAL_INVALIDATED, "invalidate"),
        (trial_id("t02"), EventType.INCIDENT_OPENED, "fail_infra"),
        (trial_id("t02"), EventType.TRIAL_INVALIDATED, "invalidate"),
        (trial_id("t03"), EventType.INCIDENT_OPENED, "finish"),
        (trial_id("t03"), EventType.INCIDENT_OPENED, "fail_infra"),
        (trial_id("t03"), EventType.TRIAL_INVALIDATED, "invalidate"),
    ]


async def test_trials_of_a_batch_aborted_earlier_are_closed_on_the_next_run(
    world: ServiceWorld,
) -> None:
    """A duty that died between the abort and the trial closing catches up on its next run."""
    await running_batch(world)
    await trials_of_the_run(world)
    await world.move("running", "aborted")
    await world.duties.project()

    await world.duties.abort_dead()

    states = await trial_states(world)
    assert states["t02"] == ("invalid", "invalid")
    assert states["t03"] == ("invalid", "invalid")


async def test_a_batch_that_finished_before_its_lease_ended_is_not_aborted(
    world: ServiceWorld,
) -> None:
    await running_batch(world)
    # The owner's order on a normal finish: the move out of Running, then the release.
    await world.move("running", "graded")
    await owner_lease(world).release()

    await world.duties.abort_dead()

    assert [e.payload["to_state"] for e in await world.events.read(BATCH)] == [
        "frozen",
        "running",
        "graded",
    ]
    assert await batch_state(world) == "running"  # the projection catches up on its own tick
    await world.duties.project()
    assert await batch_state(world) == "graded"


async def test_a_running_batch_without_an_owner_lease_is_left_running(
    world: ServiceWorld,
) -> None:
    await world.move("draft", "frozen")
    await world.move("frozen", "running")
    await world.duties.project()
    world.clock.advance(10 * TTL_S)

    await world.duties.abort_dead()

    assert await batch_state(world) == "running"


async def test_a_fenced_owner_cancels_its_work(world: ServiceWorld) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def work() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    owner = BatchOwner(world.db, BATCH, holder=OWNER, clock=world.clock, ttl_s=TTL_S)
    holding = asyncio.ensure_future(owner.hold(work))
    await started.wait()
    with pytest.raises(BatchOwnershipLost):
        await BatchOwner(world.db, BATCH, holder="other:1", clock=world.clock, ttl_s=TTL_S).hold(
            work
        )

    # The owner stalls past its expiry and the service fences it before it renews.
    await owner_lease(world).release()
    assert await world.stores.owners.fence(BATCH)
    world.clock.advance(TTL_S / 3)

    with pytest.raises(BatchOwnershipLost):
        await asyncio.wait_for(holding, timeout=5)
    assert cancelled.is_set()
