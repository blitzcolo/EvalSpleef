"""Deadlines and liveness on the injected clock: the races that bound agent turns and observations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable

from .protocols import Clock

HEARTBEAT_INTERVAL_S = 15.0
MISSED_HEARTBEATS = 3
"""PRD B.3: the shell beats every 15 s; three missed beats in a row mean it hangs."""


class DeadlineExceeded(Exception):
    """An awaited step ran past its deadline on the injected clock."""


class AgentHung(Exception):
    """The agent runner missed ``MISSED_HEARTBEATS`` heartbeats in a row."""


class Suspension:
    """The trial's clocks stand still while a human holds it (PRD B.2 running -> paused_manual).

    Deadlines that sleep through :meth:`sleep` stop while held; ``paused_s`` is the held time
    so far, which the wall-clock budget leaves out.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.paused_s = 0.0
        self._running = asyncio.Event()
        self._running.set()
        self._held = asyncio.Event()
        self._since = 0.0

    @property
    def held(self) -> bool:
        return self._held.is_set()

    def hold(self) -> None:
        self._since = self.clock.now()
        self._running.clear()
        self._held.set()

    def release(self) -> None:
        self.paused_s += self.clock.now() - self._since
        self._held.clear()
        self._running.set()

    async def sleep(self, seconds: float) -> None:
        """Sleep ``seconds`` of time during which the trial is not held."""
        remaining = seconds
        while True:
            await self._running.wait()
            started = self.clock.now()
            timer = asyncio.ensure_future(self.clock.sleep(remaining))
            held = asyncio.ensure_future(self._held.wait())
            try:
                await asyncio.wait({timer, held}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                timer.cancel()
                held.cancel()
                await asyncio.gather(timer, held, return_exceptions=True)
            if not self._held.is_set():
                return
            remaining -= self._since - started


async def race[T](
    clock: Clock, work: Awaitable[T], seconds: float, suspension: Suspension | None = None
) -> T:
    """Await ``work`` for at most ``seconds`` of the injected clock, not counting the time
    ``suspension`` holds the trial."""
    job = asyncio.ensure_future(work)
    timer = asyncio.ensure_future(
        clock.sleep(seconds) if suspension is None else suspension.sleep(seconds)
    )
    try:
        await asyncio.wait({job, timer}, return_when=asyncio.FIRST_COMPLETED)
        if job.done():
            return job.result()
        raise DeadlineExceeded
    finally:
        job.cancel()
        timer.cancel()
        await asyncio.gather(job, timer, return_exceptions=True)


class Heartbeat:
    """The agent runner's liveness beats (``AgentRunner.watch_heartbeat``)."""

    def __init__(self, clock: Clock, suspension: Suspension | None = None) -> None:
        self.clock = clock
        self.suspension = suspension
        """While it holds the trial the watchdog does not check; a release counts as a beat."""
        self.enabled = False
        """Whether the agent runner sends liveness beats at all."""
        self.last = 0.0

    def beat(self) -> None:
        self.last = self.clock.now()

    async def watched[T](self, work: Awaitable[T]) -> T:
        """Await ``work``; raise ``AgentHung`` once ``MISSED_HEARTBEATS`` beats in a row are missed."""
        clock = self.clock
        self.last = clock.now()

        suspension = self.suspension

        async def watchdog() -> None:
            while clock.now() - self.last < MISSED_HEARTBEATS * HEARTBEAT_INTERVAL_S:
                if suspension is None:
                    await clock.sleep(HEARTBEAT_INTERVAL_S)
                else:
                    await suspension.sleep(HEARTBEAT_INTERVAL_S)

        job = asyncio.ensure_future(work)
        dog = asyncio.ensure_future(watchdog())
        try:
            await asyncio.wait({job, dog}, return_when=asyncio.FIRST_COMPLETED)
            if job.done():
                return job.result()
            raise AgentHung
        finally:
            job.cancel()
            dog.cancel()
            await asyncio.gather(job, dog, return_exceptions=True)
