"""The resident service's endpoint duties: ticket expiry, deployment refresh, health loop."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio

from evalspleef.control.batch.lifecycle import batch_transition_event
from evalspleef.control.probes.clock import iso_utc
from evalspleef.control.service import AlertLog, BatchOwnerLeases, Duties, ServiceStores
from evalspleef.control.store import BatchStateRepository, connect, migrate
from evalspleef.control.store.db import Database
from evalspleef.control.store.repos import GradeRepository, HostRepository, TrialRepository
from evalspleef.spi.model import EndpointHandle, EndpointState, ModelSpec
from evalspleef.testing.mock_endpoint import MockApiProvider

from .test_warm_retire_health import ready_endpoint

MakeWorld = Callable[..., Awaitable[Any]]
SpecFactory = Callable[..., ModelSpec]


@pytest_asyncio.fixture
async def service_db() -> AsyncIterator[Database]:
    db = await connect("sqlite:///:memory:")
    await migrate(db)
    yield db
    await db.close()


def duties_for(world: Any, db: Database) -> Duties:
    stores = ServiceStores(
        events=world.events,
        batches=BatchStateRepository(db),
        trials=TrialRepository(db),
        grades=GradeRepository(db),
        hosts=HostRepository(db),
        endpoints=world.endpoints,
        owners=BatchOwnerLeases(db, holder="control-service", clock=world.clock),
    )
    return Duties(
        stores,
        alerts=AlertLog(world.events, clock=world.clock, actor="control-service"),
        clock=world.clock,
        endpoint_manager=world.manager,
        lease_manager=None,
        hf_token_expiry={},
    )


async def test_ticket_duty_fails_an_endpoint_whose_deploy_ticket_is_24_hours_old(
    make_world: MakeWorld, spec_factory: SpecFactory, service_db: Database
) -> None:
    world = await make_world()
    handle = await world.manager.register(spec_factory())
    duties = duties_for(world, service_db)

    world.clock.advance(86_400 - 1)
    await duties.expire_tickets()
    assert (await world.manager.get(handle.endpoint_id)).state is EndpointState.AWAITING_OPERATOR

    world.clock.advance(1)
    await duties.expire_tickets()
    assert (await world.manager.get(handle.endpoint_id)).state is EndpointState.FAILED
    (ticket,) = await world.manager.tickets(handle.endpoint_id)
    assert ticket.status == "expired"
    await world.assert_row_matches_log(handle.endpoint_id)


async def test_refresh_duty_moves_a_finished_api_deployment_to_verifying(
    make_world: MakeWorld,
    spec_factory: SpecFactory,
    service_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deploy = MockApiProvider.deploy
    provider_ready = False

    async def deploying(self: MockApiProvider, spec: ModelSpec, plan: Any) -> EndpointHandle:
        handle = await deploy(self, spec, plan)
        handle.state = EndpointState.DEPLOYING
        return handle

    async def status(self: MockApiProvider, handle: EndpointHandle) -> EndpointState:
        return EndpointState.READY if provider_ready else EndpointState.DEPLOYING

    monkeypatch.setattr(MockApiProvider, "deploy", deploying)
    monkeypatch.setattr(MockApiProvider, "status", status)
    world = await make_world(mode="api")
    handle = await world.manager.register(spec_factory())
    assert handle.state is EndpointState.DEPLOYING
    duties = duties_for(world, service_db)

    await duties.refresh_endpoints()
    assert (await world.manager.get(handle.endpoint_id)).state is EndpointState.DEPLOYING

    provider_ready = True
    await duties.refresh_endpoints()
    assert (await world.manager.get(handle.endpoint_id)).state is EndpointState.VERIFYING
    await world.assert_row_matches_log(handle.endpoint_id)


async def test_health_duty_wakes_a_sleeping_endpoint_of_a_running_batch(
    make_world: MakeWorld, spec_factory: SpecFactory, service_db: Database
) -> None:
    world = await make_world(mode="api")
    endpoint_id = await ready_endpoint(world, spec_factory())
    await world.manager.retire(endpoint_id, "sleep")
    duties = duties_for(world, service_db)

    await duties.health()  # no batch is Running: no request, the endpoint stays asleep
    assert (await world.manager.get(endpoint_id)).state is EndpointState.SLEEPING

    move = {"from_state": "frozen", "to_state": "running"}
    await world.events.append(
        batch_transition_event(
            "b1", move, ts=iso_utc(world.clock.now()), actor="test", endpoint_ids=[endpoint_id]
        )
    )
    await duties.project()
    await duties.health()

    assert (await world.manager.get(endpoint_id)).state is EndpointState.WARM
    woke = [e for e in await world.events_in("b1") if str(e.type) == "endpoint.warm"]
    assert [(e.payload["from_state"], e.payload["reason"]) for e in woke] == [
        ("sleeping", "health_ok")
    ]
