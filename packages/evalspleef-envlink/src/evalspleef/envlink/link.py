"""One hop connection to one relay (spec 4): hello, subscription, forwarding, liveness.

C connects to *every* configured relay and subscribes on each; the session picks whichever
path completes the handshake. A link never gives up on its own: it retries with full-round
backoff and full jitter until the session closes it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import aiohttp
from aiohttp import ClientWebSocketResponse, WSMsgType

from .clock import Clock
from .errors import FrameError, SessionLost
from .frames import FRAME_MAX, Header, decode, encode
from .liveness import PONG_TIMEOUT_S, HopWebSocket, liveness, widened

ATTEMPT_BUDGET_S = 6.0
ATTEMPT_BUDGET_MAX_S = 120.0
BACKOFF_BASE_S = 0.5
BACKOFF_CAP_S = 30.0

LinkKind = Literal["subbed", "online", "offline", "frame", "down", "fatal"]

log = logging.getLogger(__name__)


def attempt_budget(failures: int) -> float:
    """The budget of an attempt after ``failures`` consecutive failures: 6 s, doubling, 120 s at most.

    A fixed 6 s can never complete TCP, TLS and the handshake on a path with a 2 s one-way delay,
    so a relay cut off there would never come back (spec 4.7).
    """
    return min(ATTEMPT_BUDGET_S * (1 << min(failures, 8)), ATTEMPT_BUDGET_MAX_S)


@dataclass(frozen=True)
class RelaySettings:
    """How to reach one relay: URL, pinned-root TLS context and the client's token."""

    url: str
    context: ssl.SSLContext
    token: str
    proxy: str | None = None
    heartbeat_s: float | None = None


@dataclass(frozen=True)
class LinkEvent:
    """What one connection told the session; ``generation`` identifies the connection."""

    link: RelayLink
    generation: int
    kind: LinkKind
    online: bool = False
    payload: bytes = b""
    error: SessionLost | None = None


class RelayLink:
    def __init__(
        self,
        *,
        url: str,
        context: ssl.SSLContext,
        token: str,
        env_id: str,
        session_id: str,
        epoch: int,
        client_instance: str,
        conn_seq: Callable[[], int],
        events: asyncio.Queue[LinkEvent],
        clock: Clock,
        rng: random.Random | None = None,
        proxy: str | None = None,
        heartbeat_s: float | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.env_id = env_id
        self._context = context
        self._token = token
        self._session_id = session_id
        self._epoch = epoch
        self._client_instance = client_instance
        self._conn_seq = conn_seq
        self._events = events
        self._clock = clock
        self._rng = rng or random.Random()
        self._proxy = proxy
        self._heartbeat_s = heartbeat_s
        self.generation = 0
        self.task: asyncio.Task[None] | None = None
        self.last_error: str | None = None
        self.attempts = 0
        self._closed = asyncio.Event()
        self._ws: ClientWebSocketResponse | None = None
        self._last_recv = 0.0
        self.pong_timeout_s = PONG_TIMEOUT_S
        self._peer_declared_dead = False

    def start(self) -> None:
        self.task = asyncio.create_task(self._run(), name=f"envlink relay {self.url}")

    async def _run(self) -> None:
        failures = 0
        while not self._closed.is_set():
            self.attempts += 1
            try:
                await self._serve_once(attempt_budget(failures))
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A dead relay is a dial failure, not a session failure: another relay may work.
                self.last_error = f"{type(exc).__name__}: {exc}"
                failures += 1
                log.debug("envlink relay %s attempt failed: %s", self.url, self.last_error)
            if self._closed.is_set():
                return
            if failures:
                pause = min(BACKOFF_BASE_S * 2 ** (failures - 1), BACKOFF_CAP_S)
                await self._clock.sleep(self._rng.uniform(0.0, pause))

    async def _serve_once(self, budget_s: float) -> None:
        timeout = aiohttp.ClientTimeout(total=budget_s)
        async with (
            aiohttp.ClientSession(
                timeout=timeout, trust_env=False, ws_response_class=HopWebSocket
            ) as session,
            session.ws_connect(
                f"{self.url}/v1/client",
                ssl=self._context,
                proxy=self._proxy,
                heartbeat=self._heartbeat_s,
                max_msg_size=FRAME_MAX,
            ) as ws,
        ):
            if not isinstance(ws, HopWebSocket):
                raise TypeError(f"ws_connect returned {type(ws).__name__}, not HopWebSocket")
            ws.count_arrivals(self._arrived)
            await self._handshake(ws)
            self._ws = ws
            self.generation += 1
            self._last_recv = self._clock.now()
            try:
                await self._serve(ws)
            finally:
                self._ws = None
                await self._emit("down")
                await _close(ws)

    async def _serve(self, ws: ClientWebSocketResponse) -> None:
        """Read until the connection or its liveness check ends, whichever comes first."""
        reading = asyncio.create_task(self._read(ws))
        liveness_task = asyncio.create_task(
            liveness(ws, self._clock, lambda: self._last_recv, self.pong_timeout_s)
        )
        done, pending = await asyncio.wait(
            {reading, liveness_task}, return_when=asyncio.FIRST_COMPLETED
        )
        declared_dead = liveness_task in done and liveness_task.exception() is None
        self.pong_timeout_s = widened(
            self.pong_timeout_s, declared_dead or self._peer_declared_dead
        )
        self._peer_declared_dead = False
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()

    def _arrived(self) -> None:
        """Any received byte is life, even one in the middle of a frame (spec 4.5)."""
        self._last_recv = self._clock.now()

    async def _handshake(self, ws: ClientWebSocketResponse) -> None:
        await ws.send_bytes(
            encode(
                {
                    "t": "hello",
                    "v": 1,
                    "role": "client",
                    "token": self._token,
                    "client_instance": self._client_instance,
                    "conn_seq": self._conn_seq(),
                }
            )
        )
        message = await ws.receive()
        if message.type != WSMsgType.BINARY:
            raise ConnectionError(f"relay {self.url} closed during hello: {message}")
        header = decode(message.data).header
        if header.get("t") == "error":
            raise ConnectionError(f"relay refused hello: {header.get('code')} {header.get('msg')}")
        if header.get("t") != "welcome":
            raise ConnectionError(f"relay answered hello with {header.get('t')!r}")
        await ws.send_bytes(
            encode(
                {
                    "t": "sub",
                    "env_id": self.env_id,
                    "session_id": self._session_id,
                    "epoch": self._epoch,
                }
            )
        )

    async def _read(self, ws: ClientWebSocketResponse) -> None:
        while True:
            message = await ws.receive()
            if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                # The relay's liveness verdict on this path counts like our own (spec 4.5).
                self._peer_declared_dead = (
                    message.type == WSMsgType.CLOSE and message.extra == "dead"
                )
                return
            if message.type == WSMsgType.TEXT:
                await ws.close(code=1003, message=b"text messages are a protocol error")
                return
            if message.type != WSMsgType.BINARY:
                continue
            try:
                frame = decode(message.data)
            except FrameError as exc:
                code = 1009 if exc.code == "frame_too_large" else 1007
                await ws.close(code=code, message=str(exc.code).encode())
                return
            await self._hop(ws, frame.header, frame.payload)

    async def _hop(self, ws: ClientWebSocketResponse, header: Header, payload: bytes) -> None:
        match header["t"]:
            case "ping":
                await ws.send_bytes(encode({"t": "pong", "n": header.get("n", 0)}))
            case "pong":
                pass
            case "subbed":
                await self._emit("subbed", online=bool(header.get("env_online")))
            case "peer":
                if header.get("env_id") != self.env_id:
                    return
                await self._emit(
                    "online" if header.get("online") else "offline",
                    online=bool(header.get("online")),
                )
            case "fwd":
                await self._emit("frame", payload=payload)
            case "unsub":
                if header.get("reason") == "fenced":
                    await self._emit(
                        "fatal",
                        error=SessionLost("fenced", "another client activated this env session"),
                    )
                    self._closed.set()
                    await ws.close(code=1000, message=b"fenced")
            case "kick" | "error" | "welcome":
                await ws.close(code=1000)
            case _:
                await ws.close(code=1002, message=b"unknown_type")

    async def send_inner(self, payload: bytes) -> None:
        """Carry one end-to-end frame inside ``fwd`` on this connection."""
        if self._ws is None or self._ws.closed:
            raise ConnectionError(f"relay {self.url} is not connected")
        await self._ws.send_bytes(encode({"t": "fwd", "env_id": self.env_id}, payload))

    async def drop(self) -> None:
        """End the current connection; the link redials."""
        if self._ws is not None:
            await _close(self._ws)

    async def close(self) -> None:
        self._closed.set()
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        if self._ws is not None:
            await _close(self._ws)

    async def _emit(
        self,
        kind: LinkKind,
        *,
        online: bool = False,
        payload: bytes = b"",
        error: SessionLost | None = None,
    ) -> None:
        await self._events.put(
            LinkEvent(
                link=self,
                generation=self.generation,
                kind=kind,
                online=online,
                payload=payload,
                error=error,
            )
        )


async def _close(ws: ClientWebSocketResponse) -> None:
    """Close a connection that may already be dead; a close failure is not a session error."""
    try:
        await ws.close()
    except (TimeoutError, aiohttp.ClientError, OSError) as exc:
        log.debug("closing relay connection failed: %s: %s", type(exc).__name__, exc)
