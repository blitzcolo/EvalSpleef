"""Each scheduled duty of the resident service, driven by a fake clock over a real store."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from evalspleef.control.probes.clock import iso_utc
from evalspleef.control.service import AlertKind, DutyConfig
from evalspleef.control.store.rows import HostRow, TrialRow
from evalspleef.core.events import EventType

from .conftest import BATCH, ORPHAN_AFTER_S, ServiceWorld, lease_request

TRIAL = "web-001.alpha.terminus.e1.t01"


def live_sandboxes(world: ServiceWorld) -> list[str]:
    return [s.id for s in world.provider.created_sandboxes() if not s.destroyed]


async def test_projection_follows_the_batch_lifecycle_events(world: ServiceWorld) -> None:
    await world.move("draft", "frozen")
    await world.move("frozen", "running", ["ep_alpha"])
    await world.duties.project()

    row = await world.stores.batches.get(BATCH)
    assert row is not None
    assert (row.state, row.endpoint_ids, row.last_seq) == ("running", ("ep_alpha",), 2)

    await world.move("running", "graded")
    await world.duties.project()
    row = await world.stores.batches.get(BATCH)
    assert row is not None
    assert (row.state, row.endpoint_ids, row.last_seq) == ("graded", ("ep_alpha",), 3)


async def test_reap_destroys_a_dead_batchs_sandbox_past_the_age_threshold(
    world: ServiceWorld,
) -> None:
    await world.move("draft", "frozen")
    await world.duties.project()
    # A batch process that died without tearing down its sandbox.
    orphan = await world.lease_manager().provision(lease_request())

    world.clock.advance(ORPHAN_AFTER_S - 1)
    await world.duties.reap_orphans()
    assert live_sandboxes(world) == [orphan.sandbox.id]
    assert await world.alerts() == []

    world.clock.advance(1)
    await world.duties.reap_orphans()
    assert live_sandboxes(world) == []
    reaped = [
        e for e in await world.events.read(BATCH) if e.type is EventType.SANDBOX_ORPHAN_REAPED
    ]
    assert [(e.trial_id, e.payload["lease_id"]) for e in reaped] == [(TRIAL, orphan.lease_id)]
    (alert,) = await world.alerts()
    assert (alert.kind, alert.subject, alert.detail["reaped"]) == (
        AlertKind.ORPHAN_SANDBOX,
        BATCH,
        1,
    )

    await world.duties.reap_orphans()
    assert len(await world.alerts()) == 1


async def test_a_trial_paused_past_thirty_minutes_is_invalidated(world: ServiceWorld) -> None:
    await world.move("frozen", "running")
    transitions = [
        (EventType.TRIAL_CREATED, None),
        (EventType.TRIAL_LEASED, ("lease", "pending", "leased")),
        (EventType.TRIAL_STARTED, ("start", "leased", "running")),
        (EventType.INCIDENT_OPENED, ("pause", "running", "paused_manual")),
    ]
    for event_type, step in transitions:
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
    await world.duties.project()

    world.clock.advance(1799)
    await world.duties.expire_paused()
    row = await world.stores.trials.get(BATCH, TRIAL)
    assert row is not None and row.state == "paused_manual"

    world.clock.advance(1)
    await world.duties.expire_paused()
    row = await world.stores.trials.get(BATCH, TRIAL)
    assert row is not None and (row.state, row.validity) == ("invalid", "invalid")
    (notice,) = [e for e in await world.events.read(BATCH) if e.type is EventType.TRIAL_INVALIDATED]
    assert notice.payload["code"] == "P5"


async def test_scan_alerts_once_on_a_lost_heartbeat_and_an_expiring_token(
    world: ServiceWorld,
) -> None:
    today = datetime.fromtimestamp(world.clock.now(), UTC).date()
    duties = world.make_duties(
        token_expiry={
            "vault://hf/soon": today + timedelta(days=10),
            "vault://hf/later": today + timedelta(days=60),
        }
    )
    await duties.on_leadership()
    for host_id, age_s in (("mac-1", 121), ("mac-2", 30)):
        await world.stores.hosts.upsert(
            HostRow(
                host_id=host_id,
                instance="tart",
                os="macos",
                hw="m4",
                hostd_version="1.0",
                state="active",
                last_heartbeat=iso_utc(world.clock.now() - age_s),
            )
        )

    await duties.scan()
    await duties.scan()

    raised = sorted((a.kind, a.subject) for a in await world.alerts())
    assert raised == [
        (AlertKind.HEARTBEAT_LOST, "mac-1"),
        (AlertKind.HF_TOKEN_EXPIRING, "vault://hf/soon"),
    ]


async def test_quota_and_frequent_cold_start_alerts_come_from_new_events(
    world: ServiceWorld,
) -> None:
    budget = {"dimension": "batch_usd", "used": 25.0, "limit": 30.0}
    await world.append(EventType.BUDGET_THRESHOLD, {**budget, "threshold": 0.8}, trial_id=TRIAL)
    await world.append(EventType.BUDGET_THRESHOLD, {**budget, "threshold": 1.0}, trial_id=TRIAL)
    await world.append(EventType.BUDGET_THRESHOLD, {**budget, "threshold": 1.0}, trial_id=TRIAL)
    await world.append(
        EventType.INCIDENT_OPENED, {"kind": "sandbox_quota_exhausted", "provider": "docker-a"}
    )
    for endpoint_id, count in (("ep_hot", 3), ("ep_ok", 2)):
        for _ in range(count):
            await world.append(
                EventType.ENDPOINT_COLD_START, {"endpoint_id": endpoint_id}, batch_id="endpoints"
            )
            world.clock.advance(600)

    await world.duties.project()
    await world.duties.project()

    keys = sorted(a.key for a in await world.alerts())
    hour = iso_utc(world.clock.now() - 2 * 600)[:13]
    assert keys == [
        f"frequent_cold_starts:ep_hot:{hour}",
        f"quota_exceeded:{BATCH}:batch_usd",
        f"quota_exceeded:{BATCH}:sandbox:docker-a",
        f"quota_near:{BATCH}:batch_usd",
    ]


async def test_a_new_leader_replays_the_log_without_raising_alerts_twice(
    world: ServiceWorld,
) -> None:
    await world.move("draft", "frozen")
    await world.move("frozen", "running", ["ep_alpha"])
    budget = {"dimension": "batch_usd", "used": 25.0, "limit": 30.0, "threshold": 1.0}
    await world.append(EventType.BUDGET_THRESHOLD, budget, trial_id=TRIAL)
    await world.duties.on_leadership()
    await world.duties.project()
    before = await world.stores.batches.get(BATCH)

    restarted = world.make_duties(config=DutyConfig())
    await restarted.on_leadership()
    await restarted.project()

    assert await world.stores.batches.get(BATCH) == before
    assert [a.kind for a in await world.alerts()] == [AlertKind.QUOTA_EXCEEDED]
