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


async def race[T](clock: Clock, work: Awaitable[T], seconds: float) -> T:
    """Await ``work`` for at most ``seconds`` of the injected clock."""
    job = asyncio.ensure_future(work)
    timer = asyncio.ensure_future(clock.sleep(seconds))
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

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.enabled = False
        """Whether the agent runner sends liveness beats at all."""
        self.last = 0.0

    def beat(self) -> None:
        self.last = self.clock.now()

    async def watched[T](self, work: Awaitable[T]) -> T:
        """Await ``work``; raise ``AgentHung`` once ``MISSED_HEARTBEATS`` beats in a row are missed."""
        clock = self.clock
        self.last = clock.now()

        async def watchdog() -> None:
            while clock.now() - self.last < MISSED_HEARTBEATS * HEARTBEAT_INTERVAL_S:
                await clock.sleep(HEARTBEAT_INTERVAL_S)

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
