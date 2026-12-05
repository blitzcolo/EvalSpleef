"""Outbound frames: the send lock, sequence stamping, back-pressure and replay.

One lock orders everything on the wire, so replayed frames always precede new requests after a
handshake. Waiting for a path never happens with that lock held: the session's pump needs it to
replay, and a caller holding it while waiting would deadlock the recovery it waits for.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from .ctl import ControlFlow
from .errors import SessionLost
from .frames import INNER_FRAME_MAX, Header, encode
from .link import RelayLink


class Sender:
    def __init__(
        self,
        flow: ControlFlow,
        *,
        active: Callable[[], RelayLink | None],
        ready: asyncio.Event,
        lost: Callable[[], SessionLost | None],
    ) -> None:
        self._flow = flow
        self._active = active
        self._ready = ready
        self._lost = lost
        self._lock = asyncio.Lock()

    async def request(self, header: Header) -> None:
        """Send one sequenced control frame, waiting out a disconnect.

        Stamped once: if the connection dies mid-send, the frame stays in the replay buffer and
        is replayed after the next handshake instead of taking a second sequence number.
        """
        stamped: Header | None = None
        while True:
            if stamped is None:
                await self._flow.wait_space()
            await self._wait_path()
            async with self._lock:
                link = self._active()
                if link is None:
                    continue
                if stamped is None:
                    stamped = self._flow.stamp({"t": "ctl", **header})
                try:
                    await link.send_inner(encode(stamped, limit=INNER_FRAME_MAX))
                    return
                except ConnectionError:
                    pass
            await self._path_changed(link)

    async def send_data(self, header: Header, payload: bytes) -> None:
        """Send one unsequenced data frame; a path switch is visible through the inbox."""
        while True:
            await self._wait_path()
            async with self._lock:
                link = self._active()
                if link is None:
                    continue
                try:
                    await link.send_inner(encode(header, payload, limit=INNER_FRAME_MAX))
                    return
                except ConnectionError:
                    pass
            await self._path_changed(link)

    async def replay(self) -> None:
        """Re-send the unacknowledged control frames, with the ack refreshed."""
        for header in self._flow.replay():
            await self.on_active(encode(header, limit=INNER_FRAME_MAX))

    async def acknowledge(self, ack: int) -> None:
        await self.on_active(encode({"t": "ack", "ack": ack}))

    async def on_active(self, payload: bytes) -> None:
        """Send on the current path if there is one; used by the pump for acks and replay."""
        async with self._lock:
            link = self._active()
            if link is not None:
                try:
                    await link.send_inner(payload)
                except ConnectionError:
                    # The path is going down; its down event re-handshakes and the control
                    # flow replays what this frame carried.
                    return

    async def _path_changed(self, dead: RelayLink) -> None:
        """Wait until the session has moved off a link whose send failed.

        A closed link fails without suspending; retrying at once would spin without yielding
        and starve the pump that processes the link's down event.
        """
        if self._active() is not dead:
            return
        self._ready.clear()
        await self._ready.wait()

    async def _wait_path(self) -> None:
        while self._active() is None:
            error = self._lost()
            if error is not None:
                raise error
            self._ready.clear()
            if self._active() is not None:
                return
            await self._ready.wait()
