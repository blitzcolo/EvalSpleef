"""The batch owner lease: how the resident service tells a live batch process from a dead one.

``spleef batch run`` holds the ``batch:<id>`` row of ``service_lease`` from before its move into
Running until after its move out of it, renewing every third of the TTL. A process that dies
(SIGKILL, OOM, a lost host) stops renewing. Once the expiry has passed, the resident service
fences the row with the same atomic takeover the leader lease uses, so a fence can never win
against a renewal, then re-reads the batch's events and records Running -> Aborted.

The owner remembers when its tenure began. A renewal that finds another start was fenced while
it stalled, so it cancels its work instead of writing into an aborted batch.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from evalspleef.control.probes.clock import Clock
from evalspleef.control.store.db import Database
from evalspleef.spi.errors import SpleefError

from .leader import LeaderLease, LeaseRecord

__all__ = ["BatchOwner", "BatchOwnerLeases", "BatchOwnershipLost", "owner_lease_name"]

T = TypeVar("T")


def owner_lease_name(batch_id: str) -> str:
    return f"batch:{batch_id}"


class BatchOwnershipLost(SpleefError):
    """Another process holds the batch, or the resident service fenced this one as dead."""


class BatchOwner:
    """The batch process side: hold the owner lease while ``work`` runs."""

    def __init__(
        self, db: Database, batch_id: str, *, holder: str, clock: Clock, ttl_s: float
    ) -> None:
        self._batch_id = batch_id
        self._clock = clock
        self._ttl_s = ttl_s
        self._lease = LeaderLease(
            db, holder=holder, clock=clock, ttl_s=ttl_s, name=owner_lease_name(batch_id)
        )

    async def hold(self, work: Callable[[], Awaitable[T]]) -> T:
        """Run ``work()`` under the lease; raises ``BatchOwnershipLost`` and cancels it if fenced."""
        if not await self._lease.claim():
            holder = await self._lease.current_holder()
            raise BatchOwnershipLost(
                f"batch {self._batch_id} is held by {holder}", detail={"holder": holder}
            )
        record = await self._lease.record()
        assert record is not None
        running = asyncio.ensure_future(work())
        renewing = asyncio.ensure_future(self._renew(record.acquired_at))
        try:
            await asyncio.wait({running, renewing}, return_when=asyncio.FIRST_COMPLETED)
            if not running.done():
                renewing.result()  # only a lost lease ends the renewal loop
            return running.result()
        finally:
            for task in (running, renewing):
                task.cancel()
            await asyncio.gather(running, renewing, return_exceptions=True)
            await self._lease.release()

    async def _renew(self, tenure: float) -> None:
        while True:
            await self._clock.sleep(self._ttl_s / 3)
            held = await self._lease.claim()
            record = await self._lease.record()
            if not held or record is None or record.acquired_at != tenure:
                raise BatchOwnershipLost(
                    f"batch {self._batch_id} was fenced by "
                    f"{record.holder if record else 'nobody'} while its owner stalled",
                    detail={"batch_id": self._batch_id},
                )


class BatchOwnerLeases:
    """The resident service side: read and fence batch owner leases."""

    def __init__(self, db: Database, *, holder: str, clock: Clock) -> None:
        self._db = db
        self._holder = holder
        self._clock = clock

    def _lease(self, batch_id: str) -> LeaderLease:
        # A zero TTL makes the fence a takeover that ends at once: a rerun of the batch claims
        # the row freely, while a stalled owner's next renewal sees its tenure was reset.
        return LeaderLease(
            self._db,
            holder=self._holder,
            clock=self._clock,
            ttl_s=0.0,
            name=owner_lease_name(batch_id),
        )

    async def get(self, batch_id: str) -> LeaseRecord | None:
        return await self._lease(batch_id).record()

    async def fence(self, batch_id: str) -> bool:
        """Take over an expired owner lease; False when its owner renewed it in time."""
        return await self._lease(batch_id).claim()
