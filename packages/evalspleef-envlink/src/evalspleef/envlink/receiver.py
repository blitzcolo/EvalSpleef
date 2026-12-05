"""Inbound end-to-end frames: decode, sequence, deduplicate and route to the rid's inbox.

Only ``resumed``/``rejected`` are handed back to the session; everything else is consumed here.
A frame from the env is untrusted input (spec 5.7).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from .ctl import ControlFlow
from .errors import FrameError, SessionLost
from .fields import end_offsets, int_field, str_field
from .frames import INNER_FRAME_MAX, Header, decode
from .inbox import Control, Data, Inbox


class Receiver:
    def __init__(
        self,
        flow: ControlFlow,
        inboxes: dict[str, Inbox],
        acknowledge: Callable[[int], Awaitable[None]],
    ) -> None:
        self._flow = flow
        self._inboxes = inboxes
        self._acknowledge = acknowledge

    async def route(self, payload: bytes) -> Header | None:
        try:
            frame = decode(payload, limit=INNER_FRAME_MAX)
        except FrameError as exc:
            raise SessionLost("protocol", f"env sent an invalid frame: {exc.message}") from None
        kind = frame.header["t"]
        if kind in ("resumed", "rejected"):
            return frame.header
        match kind:
            case "ack":
                self._flow.on_ack(int_field(frame.header, "ack"))
            case "ctl":
                await self._control(frame.header)
            case "data":
                inbox = self._inboxes.get(str_field(frame.header, "rid"))
                if inbox is not None:
                    inbox.put(Data(frame))
            case _:
                # Unknown end-to-end types are ignored (spec 5.9 reserves pty.*).
                return None
        return None

    async def _control(self, header: Header) -> None:
        if not self._flow.accept(int_field(header, "seq", minimum=1)):
            # A duplicate or a frame beyond a gap: the env replays; nothing is delivered twice.
            return
        self._flow.on_ack(int_field(header, "ack"))
        kind = str_field(header, "k")
        rid = header.get("rid")
        if kind == "job" and isinstance(rid, str):
            state = str_field(header, "state")
            if state == "unknown":
                raise SessionLost("job_unknown", f"job {rid} lost its shim and cannot continue")
            if state == "exited":
                end_offsets(header)
        if isinstance(rid, str) and rid in self._inboxes:
            self._inboxes[rid].put(Control(header))
        await self._acknowledge(self._flow.recv)
