"""Control-plane sequencing: cumulative acks and the in-memory replay buffer (spec 5.3).

One flow per direction. ``reset`` happens on every handshake with ``reset = true``; otherwise
the flow is resumed from the peer's ``ctl_recv`` and unacknowledged frames are replayed.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .errors import SessionLost
from .frames import Header, canonical_json

REPLAY_LIMIT = 8 << 20


class ControlFlow:
    def __init__(self) -> None:
        self.sent = 0
        self.recv = 0
        self.peer_ack = 0
        self._replay: list[tuple[int, Header]] = []
        self._replay_bytes = 0
        self._space = asyncio.Event()
        self._space.set()

    @property
    def buffered_bytes(self) -> int:
        return self._replay_bytes

    def reset(self) -> None:
        self.sent = 0
        self.recv = 0
        self.peer_ack = 0
        self._replay.clear()
        self._replay_bytes = 0
        self._space.set()

    def stamp(self, header: Header) -> Header:
        self.sent += 1
        stamped = {**header, "seq": self.sent, "ack": self.recv}
        size = len(canonical_json(stamped))
        if size > REPLAY_LIMIT:
            raise SessionLost("protocol", "a single control frame exceeds the replay buffer")
        self._replay.append((self.sent, stamped))
        self._replay_bytes += size
        if self._replay_bytes > REPLAY_LIMIT:
            self._space.clear()
        return stamped

    def replay(self) -> list[Header]:
        """Unacknowledged frames, with the ack refreshed to what we have received now."""
        return [{**header, "ack": self.recv} for _, header in self._replay]

    async def wait_space(self) -> None:
        """Back-pressure: a full replay buffer blocks the sender (spec 5.1)."""
        await self._space.wait()

    def on_ack(self, ack: int) -> None:
        """A cumulative ack from the env; an ack that moves backwards voids the session."""
        if ack > self.sent:
            raise SessionLost(
                "causality", f"env acked {ack} control frames but we sent only {self.sent}"
            )
        if ack < self.peer_ack:
            raise SessionLost("causality", f"env ack moved backwards from {self.peer_ack} to {ack}")
        self.peer_ack = ack
        while self._replay and self._replay[0][0] <= ack:
            _, header = self._replay.pop(0)
            self._replay_bytes -= len(canonical_json(header))
        if self._replay_bytes <= REPLAY_LIMIT:
            self._space.set()

    def accept(self, seq: int) -> bool:
        """Deliver strictly in order: duplicates and frames beyond a gap are dropped.

        They are not an error because the env replays unacknowledged frames after a reconnect;
        a frame that never fills the gap stays undelivered.
        """
        if seq != self.recv + 1:
            return False
        self.recv = seq
        return True


class Seen:
    """What the env-agent last told us about its state (spec 5.2 ``seen``)."""

    def __init__(self) -> None:
        self.agent_instance: str | None = None
        self.incarnation: str | None = None
        self.state_rev = 0
        self.epoch = 0
        self.attached = False

    def as_header(self, ctl_sent: int, ctl_recv: int) -> dict[str, Any]:
        if not self.attached:
            return {}
        return {
            "agent_instance": self.agent_instance,
            "incarnation": self.incarnation,
            "state_rev": self.state_rev,
            "epoch": self.epoch,
            "ctl_sent": ctl_sent,
            "ctl_recv": ctl_recv,
        }
