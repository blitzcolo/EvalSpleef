"""Single-leader guard for the resident service: an expiring lease row in the shared store.

Only one service instance may run the scheduled duties against a store. Leadership is a
``service_lease`` row taken by one atomic upsert that succeeds only for the current holder
or once the previous holder's expiry has passed, so it works on SQLite (two processes on one
file) and PostgreSQL alike. The holder renews well before expiry; a crashed holder is
replaced after at most one TTL.
"""

from __future__ import annotations

from dataclasses import dataclass

from evalspleef.control.probes.clock import Clock
from evalspleef.control.store.db import Database

__all__ = ["LeaderLease", "LeaseRecord"]

_CLAIM = (
    "INSERT INTO service_lease (name, holder, acquired_at, expires_at) VALUES (%s, %s, %s, %s) "
    "ON CONFLICT (name) DO UPDATE SET holder = excluded.holder, "
    "acquired_at = CASE WHEN service_lease.holder = excluded.holder "
    "THEN service_lease.acquired_at ELSE excluded.acquired_at END, "
    "expires_at = excluded.expires_at "
    "WHERE service_lease.holder = excluded.holder OR service_lease.expires_at <= %s"
)


@dataclass(frozen=True)
class LeaseRecord:
    holder: str
    acquired_at: float
    """Start of the holder's tenure; a takeover by anyone else resets it."""
    expires_at: float


class LeaderLease:
    def __init__(
        self, db: Database, *, holder: str, clock: Clock, ttl_s: float, name: str = "control"
    ) -> None:
        self._db = db
        self._holder = holder
        self._clock = clock
        self._ttl_s = ttl_s
        self._name = name

    @property
    def holder(self) -> str:
        return self._holder

    async def claim(self) -> bool:
        """Take or renew the lease; True while this instance is the leader."""
        now = self._clock.now()
        await self._db.execute(_CLAIM, (self._name, self._holder, now, now + self._ttl_s, now))
        return await self.current_holder() == self._holder

    async def current_holder(self) -> str | None:
        record = await self.record()
        return record.holder if record is not None else None

    async def record(self) -> LeaseRecord | None:
        """The lease row as stored, or None when nobody ever claimed this name."""
        row = await self._db.fetch_one(
            "SELECT holder, acquired_at, expires_at FROM service_lease WHERE name = %s",
            (self._name,),
        )
        if row is None:
            return None
        return LeaseRecord(str(row["holder"]), float(row["acquired_at"]), float(row["expires_at"]))

    async def release(self) -> None:
        """Expire the lease now so a standby takes over without waiting out the TTL."""
        await self._db.execute(
            "UPDATE service_lease SET expires_at = %s WHERE name = %s AND holder = %s",
            (self._clock.now(), self._name, self._holder),
        )
