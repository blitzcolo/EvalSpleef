"""The clock envlink measures liveness, backoff, grace periods and disconnects on.

It must keep counting through suspension (spec 4.5). Tests inject a fake with the same two
methods (``evalspleef.testing.clock.FakeClock`` fits).
"""

from __future__ import annotations

import asyncio
import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


# CLOCK_BOOTTIME on Linux; on macOS CLOCK_MONOTONIC already counts time asleep.
_CLOCK_ID: int = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)


class BootClock:
    """Seconds since boot, including suspension."""

    def now(self) -> float:
        return time.clock_gettime(_CLOCK_ID)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
