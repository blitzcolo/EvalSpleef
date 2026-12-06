"""The persisted hostd registry: ``host`` rows and their events (TECH-DESIGN 7.5, FR-SBX-10).

hostd-gateway keeps its registry in memory in the process that runs trials (``spleef batch
run``) and writes it here through ``HostInventory``; every other process (``spleef hosts``,
the resident service) reads and moves hosts here. A move appends its event to the ``hosts``
stream inside the transaction that changes the row, and an append that fails rolls the row
back: ``host.registered`` (a registration, or heartbeats resuming after a loss or a drain),
``host.drained`` (operator or daemon drain, or maintenance) and ``host.lost`` (silent past the
loss window). Heartbeat times are liveness readings, not moves, so they carry no event.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from evalspleef.core.events import EventEnvelope, EventType, new_event_id

from ..events.base import EventStore
from ..probes.clock import iso_utc
from .repos import HostRepository
from .rows import HostRow

__all__ = ["HOST_LOSS_S", "HOST_STREAM", "HostInventory", "HostMoveRefused"]

HOST_STREAM = "hosts"
HOST_LOSS_S = 60.0
"""No heartbeat for this long and a host is lost (TECH-DESIGN 7.5)."""

HostMode = Literal["active", "draining", "maintenance"]
_LIVE = ("active", "draining", "maintenance")


class HostMoveRefused(Exception):
    """The host is not in a state the requested move starts from."""


def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


class HostInventory:
    """Registry moves with their events; also the ledger of an embedded hostd-gateway."""

    def __init__(
        self,
        hosts: HostRepository,
        events: EventStore,
        *,
        now: Callable[[], float],
        actor: str,
        instances: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self._hosts = hosts
        self._events = events
        self._now = now
        self._actor = actor
        self._instances = dict(instances or {})
        """Host id -> the configured ``remote`` instances backed by it."""

    # -- the ledger of hostd-gateway -----------------------------------------------------

    async def known_hosts(self) -> list[HostRow]:
        return await self._hosts.list_all()

    async def registered(self, host_id: str, info: Mapping[str, Any], hostd_version: str) -> None:
        now = iso_utc(self._now())
        row = HostRow(
            host_id=host_id,
            instance=",".join(self._instances.get(host_id, ())),
            os=str(info.get("os", "")),
            hw=str(info.get("machine", "")),
            hostd_version=hostd_version,
            state="active",
            last_heartbeat=now,
            registered_at=now,
            info=dict(info),
        )
        async with self._hosts.transaction():
            await self._hosts.upsert(row)
            await self._emit(
                EventType.HOST_REGISTERED,
                ts=now,
                host_id=host_id,
                instances=list(self._instances.get(host_id, ())),
                hostd_version=hostd_version,
                providers=row.providers,
            )

    async def heartbeat(self, host_id: str, mode: HostMode) -> HostMode | None:
        """Record a heartbeat; the mode the control plane wants instead, if any.

        The daemon's reported mode is authoritative, except that an operator's drain
        (``requested_mode``) stands over an ``active`` report: the row stays ``draining`` and
        the gateway forwards the drain to the daemon.
        """
        now = iso_utc(self._now())
        async with self._hosts.transaction():
            row = await self._hosts.get(host_id)
            if row is None:
                raise LookupError(f"heartbeat from host {host_id!r}, which is not registered")
            held = row.requested_mode == "draining" and mode == "active"
            effective: HostMode = "draining" if held else mode
            await self._hosts.touch(host_id, state=effective, last_heartbeat=now)
            if row.state != effective:
                await self._moved(row, effective, ts=now, by="operator" if held else "host")
        return effective if held else None

    async def lost(self, host_id: str) -> None:
        """The gateway's sweep found the host silent past the loss window."""
        async with self._hosts.transaction():
            row = await self._hosts.move(host_id, "lost", from_states=_LIVE)
            if row is not None:
                await self._lost_event(row)

    # -- moves from other processes -----------------------------------------------------

    async def mark_silent_lost(self, loss_after_s: float = HOST_LOSS_S) -> list[str]:
        """Hosts whose persisted heartbeat is older than ``loss_after_s`` turn lost; their ids.

        The move is conditional on the heartbeat read, so a heartbeat landing in between wins.
        """
        now = self._now()
        lost: list[str] = []
        for row in await self._hosts.list_all():
            if row.state not in _LIVE or now - _epoch(row.last_heartbeat) <= loss_after_s:
                continue
            async with self._hosts.transaction():
                moved = await self._hosts.move(
                    row.host_id, "lost", from_states=_LIVE, last_heartbeat=row.last_heartbeat
                )
                if moved is not None:
                    await self._lost_event(moved, loss_after_s=loss_after_s)
                    lost.append(row.host_id)
        return lost

    async def drain(self, host_id: str) -> HostRow:
        """Operator drain: no new leases; the gateway tells the daemon at its next heartbeat."""
        async with self._hosts.transaction():
            row = await self._hosts.move(host_id, "draining", from_states=("active",))
            if row is None:
                current = await self._hosts.get(host_id)
                state = "not registered" if current is None else current.state
                raise HostMoveRefused(f"host {host_id!r} is {state}; only an active host drains")
            await self._hosts.request_mode(host_id, "draining")
            await self._emit(
                EventType.HOST_DRAINED,
                ts=iso_utc(self._now()),
                host_id=host_id,
                mode="draining",
                requested_by="operator",
            )
        return row

    # -- events -------------------------------------------------------------------------

    async def _moved(self, row: HostRow, mode: HostMode, *, ts: str, by: str) -> None:
        if mode == "active":
            await self._emit(
                EventType.HOST_REGISTERED,
                ts=ts,
                host_id=row.host_id,
                resumed_from=row.state,
                hostd_version=row.hostd_version,
            )
        else:
            await self._emit(
                EventType.HOST_DRAINED,
                ts=ts,
                host_id=row.host_id,
                mode=mode,
                requested_by=by,
            )

    async def _lost_event(self, row: HostRow, *, loss_after_s: float = HOST_LOSS_S) -> None:
        await self._emit(
            EventType.HOST_LOST,
            ts=iso_utc(self._now()),
            host_id=row.host_id,
            last_heartbeat=row.last_heartbeat,
            loss_after_s=loss_after_s,
            instances=[name for name in row.instance.split(",") if name],
        )

    async def _emit(self, event_type: EventType, *, ts: str, **payload: Any) -> None:
        await self._events.append(
            EventEnvelope(
                event_id=new_event_id(),
                ts=ts,
                batch_id=HOST_STREAM,
                type=event_type,
                actor=self._actor,
                payload=payload,
            )
        )
