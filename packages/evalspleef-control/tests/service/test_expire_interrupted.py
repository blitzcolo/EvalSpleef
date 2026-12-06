"""The P5 duty leaves an interrupted trial to the live batch process that holds its sandbox."""

from __future__ import annotations

from evalspleef.control.probes.clock import iso_utc
from evalspleef.control.service.batch_owner import owner_lease_name
from evalspleef.control.service.leader import LeaderLease
from evalspleef.control.store import TrialRow
from evalspleef.core.events import EventType

from .conftest import BATCH, ServiceWorld

TRIAL = "web-001.alpha.terminus.e1.t01"
OWNER_TTL_S = 30.0


async def interrupted(world: ServiceWorld) -> None:
    """A trial a human interrupted while it ran (B.2 running -> paused_manual)."""
    await world.move("frozen", "running")
    steps = [
        (EventType.TRIAL_CREATED, None),
        (EventType.TRIAL_LEASED, ("lease", "pending", "leased")),
        (EventType.TRIAL_STARTED, ("start", "leased", "running")),
        (EventType.INCIDENT_OPENED, ("pause", "running", "paused_manual")),
    ]
    for event_type, step in steps:
        payload = (
            {}
            if step is None
            else {"transition": dict(zip(("event", "from", "to"), step, strict=True))}
        )
        await world.append(event_type, payload, trial_id=TRIAL)
    now = iso_utc(world.clock.now())
    await world.stores.trials.upsert(
        TrialRow(
            trial_id=TRIAL,
            batch_id=BATCH,
            task_id="web-001",
            model="alpha",
            shell="terminus",
            state="paused_manual",
            validity="manual",
            created_at=now,
            updated_at=now,
        )
    )


async def test_the_duty_waits_while_the_batch_owner_lives_and_expires_after_it(
    world: ServiceWorld,
) -> None:
    owner = LeaderLease(
        world.db,
        holder="batch-process",
        clock=world.clock,
        ttl_s=OWNER_TTL_S,
        name=owner_lease_name(BATCH),
    )
    assert await owner.claim()
    await interrupted(world)
    await world.duties.project()

    world.clock.advance(1801)
    assert await owner.claim()  # the batch process renews its lease as it runs
    await world.duties.expire_paused()
    row = await world.stores.trials.get(BATCH, TRIAL)
    assert row is not None and row.state == "paused_manual"

    world.clock.advance(OWNER_TTL_S + 1)  # the owner died: nobody renews
    await world.duties.expire_paused()
    row = await world.stores.trials.get(BATCH, TRIAL)
    assert row is not None and (row.state, row.validity) == ("invalid", "invalid")
    (notice,) = [e for e in await world.events.read(BATCH) if e.type is EventType.TRIAL_INVALIDATED]
    assert notice.payload["code"] == "P5"
