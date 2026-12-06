"""The end-to-end session over all configured relays (spec 5).

The pump owns the paths; :class:`Sender` orders outbound frames, :class:`Receiver` routes inbound
ones, :mod:`handshake` validates the attach/resume answers and :mod:`timing` holds the grace and
handshake timers. Calls block while no path is up and fail with ``SessionLost`` past the grace.
"""

from __future__ import annotations

import asyncio
import logging
import random

from .clock import Clock
from .ctl import ControlFlow, Seen
from .errors import SessionLost
from .frames import INNER_FRAME_MAX, Header, encode
from .handshake import rejection, resume_request, validate_resumed
from .inbox import Inbox
from .link import LinkEvent, RelayLink, RelaySettings
from .receiver import Receiver
from .sender import Sender
from .timing import DisconnectLog, Timers

HANDSHAKE_TIMEOUT_S = 20.0
HANDSHAKE_TIMEOUT_MAX_S = 120.0


def handshake_timeout(base_s: float, timeouts: int) -> float:
    """The handshake budget after ``timeouts`` consecutive timed-out handshakes: doubling, 120 s at most.

    On a lossy, slow path one round trip can stall for tens of seconds in TCP retransmission
    backoff; a fixed budget would drop every new path before its answer arrived, forever.
    """
    return min(base_s * (1 << min(timeouts, 8)), max(base_s, HANDSHAKE_TIMEOUT_MAX_S))


log = logging.getLogger(__name__)

_Path = tuple[RelayLink, int]


class Session:
    def __init__(
        self,
        *,
        session_id: str,
        env_id: str,
        client_instance: str,
        relays: list[RelaySettings],
        clock: Clock,
        grace_s: float = 600.0,
        handshake_timeout_s: float = HANDSHAKE_TIMEOUT_S,
        rng_seed: int | None = None,
    ) -> None:
        self.session_id = session_id
        self.env_id = env_id
        self.clock = clock
        self.grace_s = grace_s
        self.handshake_timeout_s = handshake_timeout_s
        self._handshake_timeouts = 0
        self.disconnect_log = DisconnectLog()
        self._timers = Timers(clock)
        self.flow = ControlFlow()
        self.seen = Seen()
        self._client_instance = client_instance
        self._rng_seed = rng_seed
        self._relays = relays
        self._events: asyncio.Queue[LinkEvent] = asyncio.Queue()
        self._inboxes: dict[str, Inbox] = {}
        self._active: _Path | None = None
        self._handshaking: _Path | None = None
        self._online: set[_Path] = set()
        self._conn_seq = 0
        self._epoch = 0
        self._lost: SessionLost | None = None
        self._pump: asyncio.Task[None] | None = None
        self._links: list[RelayLink] = []
        self._ready = asyncio.Event()
        self._attach: asyncio.Future[None] | None = None
        self._closed = False

        self._sender = Sender(
            self.flow, active=self._active_link, ready=self._ready, lost=lambda: self._lost
        )
        self._receiver = Receiver(self.flow, self._inboxes, self._sender.acknowledge)

    def start(self) -> None:
        rng = random.Random(self._rng_seed)
        for settings in self._relays:
            link = RelayLink(
                url=settings.url,
                context=settings.context,
                token=settings.token,
                env_id=self.env_id,
                session_id=self.session_id,
                epoch=self._epoch,
                client_instance=self._client_instance,
                conn_seq=self._next_conn_seq,
                events=self._events,
                clock=self.clock,
                rng=rng,
                proxy=settings.proxy,
                heartbeat_s=settings.heartbeat_s,
            )
            self._links.append(link)
            link.start()
        self._pump = asyncio.create_task(self._run(), name=f"envlink session {self.session_id}")

    def _next_conn_seq(self) -> int:
        self._conn_seq += 1
        return self._conn_seq

    # -- caller surface ------------------------------------------------------

    async def attach(self, session_id: str) -> None:
        if session_id != self.session_id:
            raise ValueError(f"this client serves session {self.session_id!r}")
        self._ensure_live()
        self._attach = asyncio.get_running_loop().create_future()
        await self._attach

    def open_inbox(self, rid: str) -> Inbox:
        self._ensure_live()
        inbox = Inbox(rid)
        self._inboxes[rid] = inbox
        return inbox

    def close_inbox(self, rid: str) -> None:
        self._inboxes.pop(rid, None)

    async def request(self, header: Header) -> None:
        """Send one sequenced control frame, waiting out a disconnect."""
        await self._sender.request(header)

    async def send_data(self, header: Header, payload: bytes) -> None:
        """Send one unsequenced data frame; a path switch is visible through the inbox."""
        await self._sender.send_data(header, payload)

    def _active_link(self) -> RelayLink | None:
        return self._active[0] if self._active is not None else None

    def _ensure_live(self) -> None:
        if self._lost is not None:
            raise self._lost

    # -- pump ----------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            event = await self._events.get()
            if self._closed:
                return
            try:
                await self._dispatch(event)
            except SessionLost as exc:
                self._fail(exc)
                return

    async def _dispatch(self, event: LinkEvent) -> None:
        if event.kind == "down":
            await self._path_down(event)
            return
        current = event.generation == event.link.generation
        if event.kind == "fatal":
            if current:
                raise event.error or SessionLost("protocol", "fatal link event without a reason")
            return
        match event.kind:
            case "subbed" | "online":
                # Presence comes from the link's live connection; it is how a path is discovered.
                if current:
                    path = self._key(event)
                    if event.kind == "online" and path == self._active:
                        # Spec 5.2: the env side registered anew behind the active path, possibly
                        # a restarted E that knows nothing of it; resume there, senders park.
                        self._active = None
                    self._online.add(path)
                    await self._maybe_handshake()
            case "offline":
                path = self._key(event)
                self._online.discard(path)
                if path in (self._active, self._handshaking):
                    await self._path_down(event)
                elif current:
                    await self._maybe_handshake()
            case "frame":
                if not self._known_path(event):
                    return  # spec 5.8: anything still arriving on an old path is dropped.
                answer = await self._receiver.route(event.payload)
                if answer is not None:
                    await self._handshake_answer(event, answer)

    def _key(self, event: LinkEvent) -> _Path:
        return event.link, event.generation

    def _known_path(self, event: LinkEvent) -> bool:
        return self._key(event) in (self._active, self._handshaking)

    async def _path_down(self, event: LinkEvent) -> None:
        path = self._key(event)
        self._online.discard(path)
        if path not in (self._active, self._handshaking):
            return
        self._active = None
        self._handshaking = None
        self._ready.set()  # senders parked on the dead path re-check and wait for a new one
        self.disconnect_log.start(self.clock.now())
        self._timers.schedule("grace", self.clock.now() + self.grace_s, self._grace_expired)
        await self._maybe_handshake()

    async def _maybe_handshake(self) -> None:
        if self._active is not None or self._handshaking is not None or self._lost is not None:
            return
        if not self._online:
            return
        link, generation = next(iter(self._online))
        self._handshaking = (link, generation)
        header = resume_request(
            session_id=self.session_id,
            client_instance=self._client_instance,
            seen=self.seen,
            ctl_sent=self.flow.sent,
            ctl_recv=self.flow.recv,
        )
        self._timers.schedule(
            "handshake",
            self.clock.now()
            + handshake_timeout(self.handshake_timeout_s, self._handshake_timeouts),
            self._handshake_expired,
        )
        await link.send_inner(encode(header, limit=INNER_FRAME_MAX))

    async def _handshake_answer(self, event: LinkEvent, header: Header) -> None:
        if self._key(event) != self._handshaking:
            return
        self._handshaking = None
        if header["t"] == "rejected":
            raise rejection(header)
        state = validate_resumed(
            header, session_id=self.session_id, seen=self.seen, ctl_sent=self.flow.sent
        )
        self._active = self._key(event)
        self._handshake_timeouts = 0
        self._online.discard(self._active)
        if state.reset:
            self.flow.reset()
        else:
            self.flow.on_ack(state.peer_recv)
        self.seen.agent_instance = state.agent_instance
        self.seen.incarnation = state.incarnation
        self.seen.state_rev = state.state_rev
        self.seen.epoch = state.epoch
        self.seen.attached = True
        self._epoch = state.epoch
        self._record_recovery()
        await self._sender.replay()
        for inbox in self._inboxes.values():
            inbox.resumed(reset=state.reset, epoch=state.epoch)
        self._ready.set()
        if self._attach is not None and not self._attach.done():
            self._attach.set_result(None)

    def _record_recovery(self) -> None:
        self.disconnect_log.recover(self.clock.now())

    # -- timers and teardown -------------------------------------------------

    async def _grace_expired(self) -> None:
        if self.disconnect_log.since is not None:
            self._fail(
                SessionLost(
                    "grace_exceeded",
                    f"no path recovered within {self.grace_s}s of the last frame",
                )
            )

    async def _handshake_expired(self) -> None:
        if self._handshaking is not None:
            self._handshake_timeouts += 1
            log.warning("envlink handshake timed out; dropping the path")
            await self._handshaking[0].drop()

    def _fail(self, error: SessionLost) -> None:
        if self._lost is not None:
            return
        self._lost = error
        self._active = None
        self._handshaking = None
        self._ready.set()
        for inbox in self._inboxes.values():
            inbox.fail(error)
        if self._attach is not None and not self._attach.done():
            self._attach.set_exception(error)
        if self._pump is not None:
            self._pump.cancel()

    async def close(self) -> None:
        """End the session: links stop, in-flight calls fail with ``SessionLost``."""
        if self._closed:
            return
        self._closed = True
        self._fail(SessionLost("closed", "the client was closed"))
        await self._timers.cancel()
        for link in self._links:
            await link.close()
        if self._pump is not None:
            await asyncio.gather(self._pump, return_exceptions=True)

    def link_errors(self) -> dict[str, str | None]:
        """Last dial failure per relay, for an attach-timeout message."""
        return {link.url: link.last_error for link in self._links}
