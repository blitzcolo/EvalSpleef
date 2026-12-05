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
MAX_PONG_TIMEOUT_S = 40.0


def widened(pong_timeout_s: float, declared_dead: bool) -> float:
    """The pong window for the next hop to the same relay (spec 4.5).

    TCP retransmission backoff keeps a live peer on a lossy path silent far longer than the
    default window, so a hop declared dead makes the next one wait four times longer, up to
    40 s; a hop that ended any other way returns to the default.
    """
    if not declared_dead:
        return PONG_TIMEOUT_S
    return min(4 * pong_timeout_s, MAX_PONG_TIMEOUT_S)


async def liveness(
    ws: ClientWebSocketResponse,
    clock: Clock,
    last_recv: Callable[[], float],
    pong_timeout_s: float = PONG_TIMEOUT_S,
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
        await clock.sleep(pong_timeout_s)
        if clock.now() - last_recv() < pong_timeout_s:
            failures = 0
            continue
        failures += 1
        if failures >= FAILURES_TO_DECLARE_DEAD:
            await ws.close(code=1001, message=b"liveness failures")
            return
