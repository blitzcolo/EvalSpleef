"""File transfers (spec 5.5) and the offset-contiguous accumulation both directions share.

Everything the env sends is untrusted: offsets must be contiguous, an overlap must repeat the
bytes we already hold, and a file is returned only after its size and SHA-256 check out.
"""

from __future__ import annotations

import hashlib
from typing import Literal

from .errors import EnvRequestError, SessionLost
from .fields import bool_field, flag, int_field, str_field
from .frames import Header
from .inbox import Control, Data, Inbox, PathReset, answer_control
from .session import Session

WINDOW_MAX = 4 << 20
"""At most 4 MiB per ``read``/``fget`` request (spec 8)."""
DATA_CHUNK = 16 << 10
"""Payload per data frame: well under the 32000-byte end-to-end frame limit."""


class Chunks:
    """Bytes of one stream or file, contiguous from ``start``.

    Replayed frames overlap what we hold; they are accepted only when the overlapping bytes
    are identical, so a reconnect cannot duplicate or rewrite output.
    """

    def __init__(self, start: int = 0) -> None:
        self.start = start
        self.data = bytearray()

    @property
    def held(self) -> int:
        return self.start + len(self.data)

    def accept(self, off: int, payload: bytes) -> None:
        if off > self.held:
            raise SessionLost(
                "protocol", f"data offset jumped from {self.held} to {off}: bytes are missing"
            )
        overlap = self.held - off
        if overlap:
            if off < self.start:
                raise SessionLost(
                    "causality", f"data offset {off} is before this read started at {self.start}"
                )
            held = bytes(self.data[off - self.start :])
            if held != payload[:overlap]:
                raise SessionLost("causality", f"env replayed different bytes at offset {off}")
            payload = payload[overlap:]
        self.data += payload


def gap_range(header: Header) -> tuple[int, int] | None:
    gap = header.get("gap")
    if gap is None:
        return None
    if (
        not isinstance(gap, list)
        or len(gap) != 2
        or any(isinstance(v, bool) or not isinstance(v, int) for v in gap)
        or not 0 <= gap[0] <= gap[1]
    ):
        raise SessionLost("protocol", f"invalid gap range {gap!r}")
    return gap[0], gap[1]


async def stat_file(session: Session, rid: str, path: str) -> Header:
    inbox = session.open_inbox(rid)
    try:
        request: Header = {"k": "fstat", "rid": rid, "path": path}
        await session.request(request)
        while True:
            item = await inbox.get()
            match item:
                case PathReset(reset=True):
                    await session.request(request)
                case PathReset():
                    continue
                case Control():
                    header = answer_control(item, kind="fstat.r", rid=rid)
                    bool_field(header, "exists")
                    return header
                case Data():
                    raise SessionLost("protocol", "fstat answered with data")
    finally:
        session.close_inbox(rid)


async def read_file(
    session: Session, rid: str, path: str, *, max_bytes: int | None = None
) -> bytes:
    """Windowed ``fget``: re-request from the offset held, verify size and SHA-256 at eof."""
    inbox = session.open_inbox(rid)
    chunks = Chunks()
    try:
        while True:
            window_end = chunks.held + WINDOW_MAX
            await session.request(
                {"k": "fget", "rid": rid, "path": path, "off": chunks.held, "max": WINDOW_MAX}
            )
            while chunks.held < window_end:
                item = await inbox.get()
                match item:
                    case PathReset():
                        break  # a new path: request again from the offset we hold
                    case Control():
                        answer_control(item, kind="data", rid=rid)
                        raise SessionLost("protocol", "fget answered with a control frame")
                    case Data(frame=frame):
                        if str_field(frame.header, "ch") != "fget":
                            raise SessionLost("protocol", "fget data carries another channel")
                        chunks.accept(int_field(frame.header, "off"), frame.payload)
                        if max_bytes is not None and len(chunks.data) > max_bytes:
                            raise EnvRequestError(
                                "quota", f"file {path} exceeds max_bytes {max_bytes}"
                            )
                        if flag(frame.header, "eof"):
                            return _verified(chunks, frame.header, path)
                        if not frame.payload:
                            raise SessionLost("protocol", "empty fget data frame without eof")
    finally:
        session.close_inbox(rid)


def _verified(chunks: Chunks, header: Header, path: str) -> bytes:
    size = int_field(header, "size")
    digest = str_field(header, "sha256")
    if size != len(chunks.data):
        raise SessionLost(
            "causality", f"env reports {size} bytes for {path} after sending {len(chunks.data)}"
        )
    actual = hashlib.sha256(bytes(chunks.data)).hexdigest()
    if actual != digest:
        raise EnvRequestError("hash_mismatch", f"file {path}: sha256 {actual} != {digest}")
    return bytes(chunks.data)


async def write_file(
    session: Session,
    rid: str,
    path: str,
    data: bytes,
    *,
    mode: int | None = None,
) -> None:
    """``fput.begin``/data/``fput.commit``; after a reconnect, resume from ``have``.

    Bytes sent are never assumed to be on disk: every path switch re-opens the transfer and
    continues from the length and prefix hash the env reports. A foreign prefix means the
    temporary file belongs to another write: abort and start again with a new rid (spec 5.5).
    """
    attempt = 0
    while True:
        current = rid if attempt == 0 else f"{rid}.{attempt}"
        if await _write_attempt(session, current, path, data, mode=mode):
            return
        attempt += 1
        if attempt > 8:
            raise EnvRequestError("hash_mismatch", f"env keeps a foreign temporary file for {path}")


async def _write_attempt(
    session: Session, rid: str, path: str, data: bytes, *, mode: int | None
) -> bool:
    """One temporary file. Returns False when the env holds a foreign prefix (retry)."""
    inbox = session.open_inbox(rid)
    begin: Header = {
        "k": "fput.begin",
        "rid": rid,
        "path": path,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if mode is not None:
        begin["mode"] = format(mode & 0o7777, "04o")
    reopens = 0
    try:
        while True:
            await session.request(begin)
            have, prefix = await _begin_answer(session, inbox, begin)
            if have > len(data):
                raise SessionLost("causality", f"env holds {have} of {len(data)} bytes for {path}")
            if hashlib.sha256(data[:have]).hexdigest() != prefix:
                await session.request({"k": "fput.abort", "rid": rid})
                await _aborted(inbox, rid)
                return False
            if await _interrupted(session, inbox, rid, data, have):
                continue
            await session.request({"k": "fput.commit", "rid": rid})
            outcome = await _committed(inbox, rid)
            if outcome == "done":
                return True
            if outcome == "reopen":
                # The commit was replayed by the control plane while the data plane was still
                # catching up: the env cannot have the whole file yet. Re-open and continue from
                # the bytes on disk instead of trusting either side's idea of what arrived.
                reopens += 1
                if reopens > 3:
                    raise EnvRequestError(
                        "hash_mismatch", f"commit of {path} kept failing across path switches"
                    )
    finally:
        session.close_inbox(rid)


async def _begin_answer(session: Session, inbox: Inbox, begin: Header) -> tuple[int, str]:
    while True:
        item = await inbox.get()
        match item:
            case PathReset(reset=True):
                await session.request(begin)
            case PathReset():
                continue
            case Control():
                header = answer_control(item, kind="fput.r", rid=inbox.rid)
                return int_field(header, "have"), str_field(header, "prefix_sha256")
            case Data():
                raise SessionLost("protocol", "fput.begin answered with data")


async def _interrupted(session: Session, inbox: Inbox, rid: str, data: bytes, have: int) -> bool:
    """Send the payload from ``have``; True when a path switch interrupted the transfer."""
    off = have
    resumes = inbox.resumes
    while off < len(data):
        if inbox.resumes != resumes:
            return True
        chunk = data[off : off + DATA_CHUNK]
        await session.send_data({"t": "data", "ch": "fput", "rid": rid, "off": off}, chunk)
        off += len(chunk)
    return False


async def _committed(inbox: Inbox, rid: str) -> Literal["done", "reset", "reopen"]:
    """Wait for ``fput.done``; ``reset``/``reopen`` mean the transfer must re-open."""
    resumes = inbox.resumes
    while True:
        item = await inbox.get()
        match item:
            case PathReset(reset=True):
                return "reset"
            case PathReset():
                continue  # the commit is replayed on the new path
            case Control(header=header) if header.get("k") == "fput.r":
                continue  # a begin re-sent across a path switch is answered twice
            case Control():
                try:
                    header = answer_control(item, kind="fput.done", rid=rid)
                except EnvRequestError as exc:
                    if exc.code in ("hash_mismatch", "bad_request") and inbox.resumes != resumes:
                        return "reopen"
                    raise
                if bool_field(header, "ok"):
                    return "done"
                code = str(header.get("code", "internal"))
                if code in ("hash_mismatch", "bad_request") and inbox.resumes != resumes:
                    return "reopen"
                raise EnvRequestError(code, str(header.get("msg", "")))
            case Data():
                raise SessionLost("protocol", "fput.commit answered with data")


async def _aborted(inbox: Inbox, rid: str) -> None:
    while True:
        item = await inbox.get()
        match item:
            case PathReset():
                continue
            case Control(header=header) if header.get("k") == "fput.r":
                continue  # a begin re-sent across a path switch is answered twice
            case Control():
                header = answer_control(item, kind="fput.done", rid=rid)
                if flag(header, "ok"):
                    raise SessionLost("protocol", "an aborted write reports ok")
                return
            case Data():
                raise SessionLost("protocol", "fput.abort answered with data")
