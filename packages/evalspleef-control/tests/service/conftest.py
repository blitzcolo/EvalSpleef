"""Fixtures: the resident service's duties over a real SQLite store, a fake clock and mock carriers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest_asyncio

from evalspleef.control.batch.lifecycle import batch_transition_event
from evalspleef.control.events import SqlEventStore
from evalspleef.control.leases import LeaseManager, LeaseRequest
from evalspleef.control.probes.clock import iso_utc
from evalspleef.control.service import (
    ALERT_STREAM,
    Alert,
    AlertLog,
    BatchOwnerLeases,
    Duties,
    DutyConfig,
    ServiceStores,
    alerts_in,
)
from evalspleef.control.store import BatchStateRepository, connect, migrate
from evalspleef.control.store.db import Database
from evalspleef.control.store.repos import (
    EndpointRepository,
    GradeRepository,
    HostRepository,
    SandboxLeaseRepository,
    TrialRepository,
)
from evalspleef.core.events import EventEnvelope, EventType, new_event_id
from evalspleef.spi.caps import Arch, Isolation, NetMode, OSFamily, RuntimeRequirements
from evalspleef.spi.sandbox import SandboxProvider, TemplateRef
from evalspleef.testing.clock import FakeClock
from evalspleef.testing.mock_sandbox import MockSandboxProvider
from evalspleef.testing.secrets import DictSecretResolver

BATCH = "2026-11-b1"
START = datetime(2026, 11, 7, 12, 0, 0, tzinfo=UTC).timestamp()
ORPHAN_AFTER_S = 900
TEMPLATE = TemplateRef(kind="oci", ref="registry.test/web:1", digest="sha256:" + "a" * 64)


class Providers:
    def __init__(self, instances: Mapping[str, SandboxProvider]) -> None:
        self._instances = dict(instances)

    def sandbox_instance(self, name: str) -> SandboxProvider:
        return self._instances[name]

    def sandbox_instances(self) -> Mapping[str, SandboxProvider]:
        return self._instances


@dataclass
class ServiceWorld:
    clock: FakeClock
    db: Database
    events: SqlEventStore
    stores: ServiceStores
    provider: MockSandboxProvider
    duties: Duties
    make_duties: Callable[..., Duties]

    def lease_manager(self) -> LeaseManager:
        """A lease manager over the same carrier, as a batch process would build one."""
        return LeaseManager(
            Providers({"docker-a": self.provider}),
            SandboxLeaseRepository(self.db),
            self.events,
            now=lambda: datetime.fromtimestamp(self.clock.now(), UTC),
        )

    async def alerts(self) -> list[Alert]:
        return alerts_in(await self.events.read(ALERT_STREAM))

    async def append(
        self,
        event_type: EventType,
        payload: Mapping[str, Any],
        *,
        batch_id: str = BATCH,
        trial_id: str | None = None,
    ) -> None:
        await self.events.append(
            EventEnvelope(
                event_id=new_event_id(),
                ts=iso_utc(self.clock.now()),
                batch_id=batch_id,
                type=event_type,
                actor="test",
                trial_id=trial_id,
                payload=dict(payload),
            )
        )

    async def move(self, from_state: str, to_state: str, endpoint_ids: Sequence[str] = ()) -> None:
        move = {"from_state": from_state, "to_state": to_state, "guards_checked": []}
        await self.events.append(
            batch_transition_event(
                BATCH, move, ts=iso_utc(self.clock.now()), actor="test", endpoint_ids=endpoint_ids
            )
        )


def lease_request(trial_id: str = "web-001.alpha.terminus.e1.t01") -> LeaseRequest:
    requirements = RuntimeRequirements(
        os=OSFamily.LINUX,
        arch=frozenset({Arch.X86_64}),
        min_isolation=Isolation.L1,
        network=NetMode.OFF,
        max_lifetime_s=3600,
    )
    return LeaseRequest(
        batch_id=BATCH,
        trial_id=trial_id,
        role="agent",
        instance="docker-a",
        requirements=requirements,
        template=TEMPLATE,
        host_id="host-1",
    )


@pytest_asyncio.fixture
async def world() -> AsyncIterator[ServiceWorld]:
    clock = FakeClock(START)
    db = await connect("sqlite:///:memory:")
    await migrate(db)
    events = SqlEventStore(db)
    await events.ensure_schema()
    provider = MockSandboxProvider("docker-a", {}, DictSecretResolver(), clock=clock)
    stores = ServiceStores(
        events=events,
        batches=BatchStateRepository(db),
        trials=TrialRepository(db),
        grades=GradeRepository(db),
        hosts=HostRepository(db),
        endpoints=EndpointRepository(db),
        owners=BatchOwnerLeases(db, holder="control-service", clock=clock),
    )

    def make_duties(
        *, token_expiry: Mapping[str, date] | None = None, config: DutyConfig | None = None
    ) -> Duties:
        reaper = LeaseManager(
            Providers({"docker-a": provider}),
            SandboxLeaseRepository(db),
            events,
            now=lambda: datetime.fromtimestamp(clock.now(), UTC),
            default_ttl_s=ORPHAN_AFTER_S,
            orphan_grace_s=0,
        )
        return Duties(
            stores,
            alerts=AlertLog(events, clock=clock, actor="control-service"),
            clock=clock,
            endpoint_manager=None,
            lease_manager=reaper,
            hf_token_expiry=token_expiry or {},
            config=config,
        )

    yield ServiceWorld(clock, db, events, stores, provider, make_duties(), make_duties)
    await events.close()
    await db.close()
