"""Single-leader guard and duty scheduling of the resident service, on one shared SQLite file."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio

from evalspleef.control.events import SqlEventStore
from evalspleef.control.service import ALERT_STREAM, AlertLog, Duty, LeaderLease, ResidentService
from evalspleef.control.store import connect, migrate
from evalspleef.control.store.db import Database
from evalspleef.testing.clock import FakeClock

from .conftest import START


@pytest_asyncio.fixture
async def two_connections(tmp_path: Path) -> AsyncIterator[tuple[Database, Database]]:
    """Two connections to one store file, as two service processes would hold."""
    url = f"sqlite:///{tmp_path / 'store.sqlite3'}"
    first = await connect(url)
    await migrate(first)
    second = await connect(url)
    yield first, second
    await second.close()
    await first.close()


def service(db: Database, clock: FakeClock, holder: str, runs: list[str]) -> ResidentService:
    async def work() -> None:
        runs.append(holder)

    return ResidentService(
        leader=LeaderLease(db, holder=holder, clock=clock, ttl_s=30.0),
        duties=[Duty("work", 60.0, work)],
        clock=clock,
        notices=AlertLog(SqlEventStore(db), clock=clock, actor="test"),
        on_leadership=lambda: _noop(),
        log=lambda message: None,
    )


async def _noop() -> None:
    return None


async def test_two_instances_on_one_store_run_duties_under_one_leader(
    two_connections: tuple[Database, Database],
) -> None:
    clock = FakeClock(START)
    runs: list[str] = []
    a = service(two_connections[0], clock, "host-a:1", runs)
    b = service(two_connections[1], clock, "host-b:2", runs)

    assert await a.tick() == ["work"]
    assert await b.tick() == []
    clock.advance(20)
    await a.tick()  # renews before the 30 s expiry
    clock.advance(20)
    assert await b.tick() == []
    assert (a.leading, b.leading) == (True, False)

    clock.advance(31)  # a stopped renewing: its lease lapses and b takes over
    assert await b.tick() == ["work"]
    assert await a.tick() == []
    assert (a.leading, b.leading) == (False, True)
    assert runs == ["host-a:1", "host-b:2"]


async def test_a_released_lease_passes_to_the_standby_at_once(
    two_connections: tuple[Database, Database],
) -> None:
    clock = FakeClock(START)
    first = LeaderLease(two_connections[0], holder="a", clock=clock, ttl_s=30.0)
    second = LeaderLease(two_connections[1], holder="b", clock=clock, ttl_s=30.0)
    assert await first.claim() and not await second.claim()

    await first.release()

    assert await second.claim()
    assert await first.current_holder() == "b"


async def test_a_failing_duty_is_recorded_and_the_others_keep_their_interval(
    two_connections: tuple[Database, Database],
) -> None:
    clock = FakeClock(START)
    db = two_connections[0]
    events = SqlEventStore(db)
    ran: list[str] = []

    async def broken() -> None:
        raise RuntimeError("carrier unreachable")

    async def healthy() -> None:
        ran.append("healthy")

    resident = ResidentService(
        leader=LeaderLease(db, holder="a", clock=clock, ttl_s=30.0),
        duties=[Duty("broken", 60.0, broken), Duty("healthy", 60.0, healthy)],
        clock=clock,
        notices=AlertLog(events, clock=clock, actor="test"),
        on_leadership=_noop,
        log=lambda message: None,
    )

    assert await resident.tick() == ["broken", "healthy"]
    clock.advance(59)
    assert await resident.tick() == []
    clock.advance(1)
    assert await resident.tick() == ["broken", "healthy"]

    assert ran == ["healthy", "healthy"]
    failures = [e.payload for e in await events.read(ALERT_STREAM)]
    assert [(f["kind"], f["duty"], f["message"]) for f in failures] == [
        ("duty_failed", "broken", "carrier unreachable")
    ] * 2
