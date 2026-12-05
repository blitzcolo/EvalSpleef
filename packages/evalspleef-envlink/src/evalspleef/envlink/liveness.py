"""Hop liveness: idle 10 s ping, 5 s pong window, three failures declare the hop dead.

Any received byte counts as life, so the caller supplies the last-receive timestamp; both
sides use a clock that counts suspension (spec 4.5).
"""

from __future__ import annotations

from collections.abc import Callable

from aiohttp import ClientWebSocketResponse

from .clock import Clock
from .frames import encode

IDLE_PING_S = 10.0
PONG_TIMEOUT_S = 5.0
FAILURES_TO_DECLARE_DEAD = 3


async def liveness(
    ws: ClientWebSocketResponse, clock: Clock, last_recv: Callable[[], float]
) -> None:
    failures = 0
    ping = 0
    while True:
        idle = max(0.0, IDLE_PING_S - (clock.now() - last_recv()))
        if idle > 0:
            await clock.sleep(idle)
            continue
        ping += 1
        await ws.send_bytes(encode({"t": "ping", "n": ping}))
        await clock.sleep(PONG_TIMEOUT_S)
        if clock.now() - last_recv() < PONG_TIMEOUT_S:
            failures = 0
            continue
        failures += 1
        if failures >= FAILURES_TO_DECLARE_DEAD:
            await ws.close(code=1001, message=b"liveness failures")
            return
