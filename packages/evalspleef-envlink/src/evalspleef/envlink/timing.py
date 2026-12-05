"""Timers and disconnect accounting on the injected SDK clock (design 计时与计分).

A disconnect interval runs from the last frame received to the first frame after recovery; the
grace timer and the handshake timer are bounded waits on the same clock, so tests advance time
instead of sleeping.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .clock import Clock


@dataclass(frozen=True)
class Disconnect:
    started_at: float
    ended_at: float
    duration_s: float


class DisconnectLog:
    def __init__(self) -> None:
        self.items: list[Disconnect] = []
        self.since: float | None = None

    def start(self, now: float) -> None:
        """Record the start of an outage; a second start while down changes nothing."""
        if self.since is None:
            self.since = now

    def recover(self, now: float) -> None:
        if self.since is None:
            return
        self.items.append(
            Disconnect(started_at=self.since, ended_at=now, duration_s=now - self.since)
        )
        self.since = None


class Timers:
    """One live timer per kind; scheduling a kind supersedes its previous timer."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._tokens: dict[str, int] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def schedule(self, kind: str, deadline: float, fire: Callable[[], Awaitable[None]]) -> None:
        token = self._tokens.get(kind, 0) + 1
        self._tokens[kind] = token

        async def run() -> None:
            await self._clock.sleep(max(0.0, deadline - self._clock.now()))
            if self._tokens.get(kind) == token:
                await fire()

        task = asyncio.create_task(run(), name=f"envlink {kind} timer")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def cancel(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
