"""The persisted hostd registry: every host move changes its row and appends its event."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
import pytest_asyncio

from evalspleef.control.events import SqlEventStore
from evalspleef.control.store import connect, migrate
from evalspleef.control.store.hosts import HOST_STREAM, HostInventory, HostMoveRefused
from evalspleef.control.store.repos import HostRepository
from evalspleef.testing.clock import FakeClock

HOST = "mini-01"
START = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC).timestamp()
INFO = {"machine": "mac-mini", "os": "darwin", "providers": [{"name": "docker"}]}


@dataclass
class World:
    clock: FakeClock
    hosts: HostRepository
    events: SqlEventStore
    inventory: HostInventory

    async def moves(self) -> list[tuple[str, dict[str, object]]]:
        return [(str(e.type), dict(e.payload)) for e in await self.events.read(HOST_STREAM)]

    async def state(self) -> str:
        row = await self.hosts.get(HOST)
        assert row is not None
        return row.state


@pytest_asyncio.fixture
async def world() -> AsyncIterator[World]:
    db = await connect("sqlite:///:memory:")
    await migrate(db)
    events = SqlEventStore(db)
    await events.ensure_schema()
    clock = FakeClock(START)
    hosts = HostRepository(db)
    inventory = HostInventory(
        hosts, events, now=clock.now, actor="test", instances={HOST: ["remote-mini"]}
    )
    yield World(clock, hosts, events, inventory)
    await events.close()
    await db.close()


async def test_registration_persists_the_host_with_its_event(world: World) -> None:
    await world.inventory.registered(HOST, INFO, "0.1.0")

    [row] = await world.inventory.known_hosts()
    assert (row.host_id, row.instance, row.state, row.providers) == (
        HOST,
        "remote-mini",
        "active",
        ["docker"],
    )
    assert row.registered_at == row.last_heartbeat == "2026-12-06T12:00:00Z"
    assert not row.lost
    assert await world.moves() == [
        (
            "host.registered",
            {
                "host_id": HOST,
                "instances": ["remote-mini"],
                "hostd_version": "0.1.0",
                "providers": ["docker"],
            },
        )
    ]


async def test_heartbeats_move_the_state_only_when_the_mode_changes(world: World) -> None:
    await world.inventory.registered(HOST, INFO, "0.1.0")
    world.clock.advance(15)
    assert await world.inventory.heartbeat(HOST, "active") is None
    await world.inventory.heartbeat(HOST, "draining")
    await world.inventory.heartbeat(HOST, "draining")
    await world.inventory.heartbeat(HOST, "active")

    row = await world.hosts.get(HOST)
    assert row is not None and row.last_heartbeat == "2026-12-06T12:00:15Z"
    kinds = [kind for kind, _ in await world.moves()]
    assert kinds == ["host.registered", "host.drained", "host.registered"]
    assert (await world.moves())[-1][1]["resumed_from"] == "draining"


async def test_an_operator_drain_stands_until_the_daemon_reports_it(world: World) -> None:
    await world.inventory.registered(HOST, INFO, "0.1.0")
    await world.inventory.drain(HOST)

    assert await world.inventory.heartbeat(HOST, "active") == "draining"
    assert await world.state() == "draining"
    assert await world.inventory.heartbeat(HOST, "draining") is None
    kinds = [kind for kind, _ in await world.moves()]
    assert kinds == ["host.registered", "host.drained"]
    # A loss does not cancel the drain: the host resumes draining.
    world.clock.advance(61)
    assert await world.inventory.mark_silent_lost() == [HOST]
    assert await world.inventory.heartbeat(HOST, "active") == "draining"
    assert await world.state() == "draining"
    assert (await world.moves())[-1][1]["requested_by"] == "operator"
    with pytest.raises(HostMoveRefused):
        await world.inventory.drain(HOST)


async def test_a_host_silent_past_sixty_seconds_turns_lost_once(world: World) -> None:
    await world.inventory.registered(HOST, INFO, "0.1.0")
    world.clock.advance(60)
    assert await world.inventory.mark_silent_lost() == []
    assert await world.state() == "active"

    world.clock.advance(1)
    assert await world.inventory.mark_silent_lost() == [HOST]
    assert await world.inventory.mark_silent_lost() == []
    await world.inventory.lost(HOST)  # the gateway's sweep agrees later: no second event

    assert await world.state() == "lost"
    lost = [payload for kind, payload in await world.moves() if kind == "host.lost"]
    assert lost == [
        {
            "host_id": HOST,
            "last_heartbeat": "2026-12-06T12:00:00Z",
            "loss_after_s": 60.0,
            "instances": ["remote-mini"],
        }
    ]
    await world.inventory.heartbeat(HOST, "active")
    assert await world.state() == "active"
    assert (await world.moves())[-1] == (
        "host.registered",
        {"host_id": HOST, "resumed_from": "lost", "hostd_version": "0.1.0"},
    )


async def test_a_heartbeat_after_the_read_keeps_the_host_alive(world: World) -> None:
    await world.inventory.registered(HOST, INFO, "0.1.0")
    [stale] = await world.hosts.list_all()
    world.clock.advance(61)
    await world.inventory.heartbeat(HOST, "active")

    moved = await world.hosts.move(
        HOST, "lost", from_states=("active",), last_heartbeat=stale.last_heartbeat
    )
    assert moved is None
    assert await world.state() == "active"
