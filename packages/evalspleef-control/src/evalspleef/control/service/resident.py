"""The resident control-plane process: owns time and runs the scheduled duties (PLAN D11).

Every ``tick_s`` of clock time the service claims or renews its leader lease. A standby only
renews its claim attempts; the leader runs each duty whose interval has elapsed. A duty that
raises is recorded as an ``incident.opened`` notice (``kind: duty_failed``) in the
``control`` stream and retried at its next interval; the other duties keep running.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from evalspleef.control.probes.clock import Clock

from .alerts import AlertLog
from .leader import LeaderLease

__all__ = ["Duty", "ResidentService"]


@dataclass(frozen=True)
class Duty:
    name: str
    interval_s: float
    run: Callable[[], Awaitable[None]]


class ResidentService:
    def __init__(
        self,
        *,
        leader: LeaderLease,
        duties: Sequence[Duty],
        clock: Clock,
        notices: AlertLog,
        on_leadership: Callable[[], Awaitable[None]],
        log: Callable[[str], None],
        tick_s: float = 5.0,
    ) -> None:
        self._leader = leader
        self._duties = tuple(duties)
        self._clock = clock
        self._notices = notices
        self._on_leadership = on_leadership
        self._log = log
        self._tick_s = tick_s
        self._leading: bool | None = None
        """None until the first claim, so the first tick always logs the role."""
        self._next_due: dict[str, float] = {}

    @property
    def leading(self) -> bool:
        return bool(self._leading)

    async def tick(self) -> list[str]:
        """Claim leadership and run the due duties; the names of the duties that ran."""
        leading = await self._leader.claim()
        if leading != self._leading:
            was_leading = self._leading
            self._leading = leading
            self._next_due.clear()
            if leading:
                self._log(f"leader: {self._leader.holder} holds the control lease")
                await self._on_leadership()
            else:
                holder = await self._leader.current_holder()
                verb = "lost the lease to" if was_leading else "waiting; the lease is held by"
                self._log(f"standby: {self._leader.holder} {verb} {holder}")
        if not leading:
            return []
        ran: list[str] = []
        for duty in self._duties:
            now = self._clock.now()
            if self._next_due.get(duty.name, now) > now:
                continue
            self._next_due[duty.name] = now + duty.interval_s
            ran.append(duty.name)
            try:
                await duty.run()
            except Exception as exc:  # recorded as an event below, then retried next interval
                self._log(f"duty {duty.name} failed: {type(exc).__name__}: {exc}")
                await self._notices.record(
                    {
                        "kind": "duty_failed",
                        "duty": duty.name,
                        "error": type(exc).__name__,
                        "message": str(exc),
                    }
                )
        return ran

    async def run(self, stop: asyncio.Event) -> None:
        """Tick until ``stop`` is set, then hand the lease back."""
        try:
            while not stop.is_set():
                await self.tick()
                sleeper = asyncio.ensure_future(self._clock.sleep(self._tick_s))
                stopper = asyncio.ensure_future(stop.wait())
                try:
                    await asyncio.wait({sleeper, stopper}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for waiter in (sleeper, stopper):
                        waiter.cancel()
                    await asyncio.gather(sleeper, stopper, return_exceptions=True)
        finally:
            if self._leading:
                await self._leader.release()
                self._log(f"released: {self._leader.holder} handed back the control lease")
