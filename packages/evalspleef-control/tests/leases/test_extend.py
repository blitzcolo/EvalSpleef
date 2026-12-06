"""Extending a lease's lifetime for a paused trial: carrier, row, event and every reaper."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from evalspleef.control.events import EventStore, open_event_store
from evalspleef.control.leases import LeaseManager
from evalspleef.control.store import connect, migrate
from evalspleef.control.store.db import Database
from evalspleef.control.store.repos import SandboxLeaseRepository
from evalspleef.core.events import EventType
from evalspleef.spi.errors import PolicyNotEnforceable
from evalspleef.testing.clock import FakeClock
from evalspleef.testing.mock_sandbox import MockSandbox, MockSandboxProvider
from evalspleef.testing.secrets import DictSecretResolver

from .conftest import BATCH, NOW, Providers

TTL_S = 1800
GRACE_S = 600


@dataclass
class World:
    clock: FakeClock
    provider: MockSandboxProvider
    leases: SandboxLeaseRepository
    events: EventStore
    manager: Callable[[], LeaseManager]


@pytest_asyncio.fixture
async def world() -> AsyncIterator[World]:
    """One clock for carrier and manager, so lifetimes are compared on the same time line."""
    clock = FakeClock(start=NOW.timestamp())
    provider = MockSandboxProvider(
        "docker-a", {"lifetime_extension": True}, DictSecretResolver(), clock=clock
    )
    db: Database = await connect("sqlite:///:memory:")
    await migrate(db)
    events = await open_event_store("sqlite:///:memory:")
    leases = SandboxLeaseRepository(db)

    def manager() -> LeaseManager:
        return LeaseManager(
            Providers({"docker-a": provider}),
            leases,
            events,
            now=lambda: datetime.fromtimestamp(clock.now(), UTC),
            orphan_grace_s=GRACE_S,
        )

    yield World(clock, provider, leases, events, manager)
    await events.close()
    await db.close()


async def test_extending_moves_the_carrier_limit_the_row_and_records_it(
    world: World, request_for: Any
) -> None:
    manager = world.manager()
    leased = await manager.provision(request_for())
    first_end = leased.expires_at

    until = await manager.extend(leased, 3600, reason="manual_interrupt")

    assert until == first_end + 3600
    sandbox = leased.sandbox
    assert isinstance(sandbox, MockSandbox) and sandbox.expires_at == until
    row = await world.leases.get(leased.lease_id)
    assert row is not None and row.expires_at == "2026-11-07T13:30:00Z"
    (event,) = [e for e in await world.events.read(BATCH) if e.type is EventType.SANDBOX_EXTENDED]
    assert event.payload == {
        "lease_id": leased.lease_id,
        "role": "agent",
        "provider": "docker-a",
        "expires_at": "2026-11-07T13:30:00Z",
        "extended_by_s": 3600,
        "reason": "manual_interrupt",
    }
    world.clock.advance(TTL_S + 1)  # past the first lifetime: the sandbox is still usable
    assert (await sandbox.exec(["true"])).exit_code == 0
    await manager.teardown(leased)


async def test_a_reaper_in_another_process_spares_an_extended_lease(
    world: World, request_for: Any
) -> None:
    holder = world.manager()
    leased = await holder.provision(request_for())
    await holder.extend(leased, 3600, reason="manual_interrupt")
    service = world.manager()  # knows nothing of the holder's live leases

    # Past the service's own orphan age (its default 3600 s TTL plus grace), inside the extension.
    world.clock.advance(3600 + GRACE_S + 100)
    assert await service.reap_once(BATCH) == 0
    sandbox = leased.sandbox
    assert isinstance(sandbox, MockSandbox) and sandbox.alive

    world.clock.advance(2000)  # past the extension and the grace
    assert await service.reap_once(BATCH) == 1
    assert not sandbox.alive


async def test_a_carrier_that_cannot_extend_refuses_before_anything_moves(
    world: World, request_for: Any
) -> None:
    fixed = MockSandboxProvider("docker-a", {}, DictSecretResolver(), clock=world.clock)
    manager = LeaseManager(
        Providers({"docker-a": fixed}),
        world.leases,
        world.events,
        now=lambda: datetime.fromtimestamp(world.clock.now(), UTC),
    )
    leased = await manager.provision(request_for())

    assert not manager.can_extend(leased)
    with pytest.raises(PolicyNotEnforceable):
        await manager.extend(leased, 3600, reason="manual_interrupt")

    row = await world.leases.get(leased.lease_id)
    assert row is not None and row.expires_at is None
    assert not [e for e in await world.events.read(BATCH) if e.type is EventType.SANDBOX_EXTENDED]
    await manager.teardown(leased)
