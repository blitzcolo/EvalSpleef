"""Per-request delivery: an inbox of answers, data frames and path-resume markers.

The session pumps everything it receives for a ``rid`` into the rid's inbox. Operations own
their inbox and decide what a reconnect means for the step they are on.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .errors import EnvRequestError, SessionLost
from .frames import Frame, Header


@dataclass(frozen=True)
class PathReset:
    reset: bool
    epoch: int


@dataclass(frozen=True)
class Control:
    header: Header


@dataclass(frozen=True)
class Data:
    frame: Frame


@dataclass(frozen=True)
class _Poison:
    """Terminal marker: the session is lost and every read must raise."""


Item = Control | Data | PathReset


class Inbox:
    def __init__(self, rid: str) -> None:
        self.rid = rid
        self.resumes = 0
        self._items: asyncio.Queue[Item | _Poison] = asyncio.Queue()
        self._lost: SessionLost | None = None

    def put(self, item: Item) -> None:
        self._items.put_nowait(item)

    def resumed(self, reset: bool, epoch: int) -> None:
        self.resumes += 1
        self._items.put_nowait(PathReset(reset=reset, epoch=epoch))

    def fail(self, error: SessionLost) -> None:
        self._lost = error
        self._items.put_nowait(_Poison())

    async def get(self) -> Item:
        item = await self._items.get()
        if isinstance(item, _Poison):
            # Re-queue the poison: every subsequent read fails too, not just the first.
            self._items.put_nowait(item)
            assert self._lost is not None
            raise self._lost
        return item


def answer_control(item: Item, *, kind: str, rid: str) -> Header:
    """Return the header of a control answer of ``kind``; anything else is a protocol error."""
    if not isinstance(item, Control):
        raise SessionLost("protocol", f"expected {kind} for {rid}, got data")
    header = item.header
    if header.get("k") == "error":
        raise EnvRequestError(
            str(header.get("code", "internal")), str(header.get("msg", "env-agent error"))
        )
    if header.get("k") != kind:
        raise SessionLost("protocol", f"expected {kind} for {rid}, got {header.get('k')!r}")
    if header.get("rid") != rid:
        raise SessionLost("protocol", f"answer for {rid} carries rid {header.get('rid')!r}")
    return header
