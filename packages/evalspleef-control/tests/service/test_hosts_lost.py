"""The hosts-lost duty: persisted heartbeats older than the window turn hosts lost."""

from __future__ import annotations

from evalspleef.control.probes.clock import iso_utc
from evalspleef.control.store.hosts import HOST_STREAM
from evalspleef.control.store.rows import HostRow

from .conftest import ServiceWorld


def _host(host_id: str, heartbeat: str, state: str = "active") -> HostRow:
    return HostRow(
        host_id=host_id,
        instance="remote-mini",
        os="darwin",
        hw="mac-mini",
        hostd_version="0.1.0",
        state=state,
        last_heartbeat=heartbeat,
    )


async def test_hosts_silent_past_the_window_turn_lost_with_one_event(world: ServiceWorld) -> None:
    now = world.clock.now()
    for row in (
        _host("silent", iso_utc(now - 61)),
        _host("beating", iso_utc(now - 30)),
        _host("draining", iso_utc(now - 90), state="draining"),
        _host("gone", iso_utc(now - 600), state="lost"),
    ):
        await world.stores.hosts.upsert(row)
    duties = world.make_duties()

    await duties.hosts_lost()
    await duties.hosts_lost()

    states = {row.host_id: row.state for row in await world.stores.hosts.list_all()}
    assert states == {"silent": "lost", "beating": "active", "draining": "lost", "gone": "lost"}
    lost = [
        event.payload["host_id"]
        for event in await world.events.read(HOST_STREAM)
        if str(event.type) == "host.lost"
    ]
    assert sorted(lost) == ["draining", "silent"]
    # The host stream is not a batch: projecting it creates no batch state.
    await duties.project()
    assert await world.stores.batches.get(HOST_STREAM) is None
