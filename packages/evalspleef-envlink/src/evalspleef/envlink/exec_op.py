"""``exec``: one idempotent command and its output read back by offset (spec 5.4).

The command is sent once per control-flow generation. After a reset the same ``rid`` is sent
again, which the env-agent deduplicates through its job record and lock, so a reconnect never
runs the command twice. Output is not replayed: it is read from the offsets the job reports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from .errors import SessionLost
from .fields import end_offsets, flag, int_field, number_field, str_field
from .files import WINDOW_MAX, Chunks, gap_range
from .frames import Header
from .inbox import Control, Data, Inbox, PathReset, answer_control
from .session import Session


@dataclass(frozen=True)
class ExecOutcome:
    exit_code: int
    stdout: bytes
    stderr: bytes
    duration_s: float
    timed_out: bool = False
    truncated: bool = False
    reclaimed: bool = False


@dataclass(frozen=True)
class _JobEnd:
    header: Header
    state: str
    ends: dict[str, int] = field(default_factory=dict)


async def run_command(
    session: Session,
    *,
    rid: str,
    command: str | Sequence[str],
    cwd: str | None,
    env: Mapping[str, str],
    timeout_s: float | None,
    background: bool,
    gc: Sequence[str] = (),
    max_output_bytes: int = 8 << 20,
) -> ExecOutcome:
    request: Header = {
        "k": "exec",
        "rid": rid,
        "env": dict(env),
        "background": background,
        "gc": list(gc),
    }
    # Unset optional fields are omitted: the spec types them, and null is not a number.
    if cwd is not None:
        request["cwd"] = cwd
    if timeout_s is not None:
        request["timeout_s"] = timeout_s
    if isinstance(command, str):
        request["shell"] = command
    else:
        request["argv"] = [str(part) for part in command]
    inbox = session.open_inbox(rid)
    try:
        await session.request(request)
        end = await _finished(inbox, session, rid, request)
        return await _collect(session, inbox, rid, end, max_output_bytes)
    finally:
        session.close_inbox(rid)


async def _finished(inbox: Inbox, session: Session, rid: str, request: Header) -> _JobEnd:
    while True:
        item = await inbox.get()
        match item:
            case PathReset(reset=True):
                # Idempotent by rid: a known rid re-attaches instead of running again.
                await session.request(request)
            case PathReset():
                continue
            case Data():
                raise SessionLost("protocol", f"job {rid} sent output before it was read")
            case Control():
                header = answer_control(item, kind="job", rid=rid)
                state = str_field(header, "state")
                match state:
                    case "accepted" | "running":
                        continue
                    case "exited" | "reclaimed":
                        return _JobEnd(header=header, state=state, ends=end_offsets(header))
                    case _:
                        raise SessionLost("protocol", f"job {rid} entered state {state!r}")


async def _collect(
    session: Session, inbox: Inbox, rid: str, end: _JobEnd, max_output_bytes: int
) -> ExecOutcome:
    header = end.header
    exit_code = int_field(header, "exit_code")
    duration = number_field(header, "duration_s")
    timed_out = flag(header, "timed_out")
    truncated = flag(header, "truncated") or end.state == "reclaimed"
    if end.state == "reclaimed":
        return ExecOutcome(
            exit_code=exit_code,
            stdout=b"",
            stderr=b"",
            duration_s=duration,
            timed_out=timed_out,
            truncated=True,
            reclaimed=True,
        )
    out_ranges, err_ranges = _plan(end.ends, max_output_bytes)
    stdout, out_gapped = await _read_stream(session, inbox, rid, "out", out_ranges, end.ends)
    stderr, err_gapped = await _read_stream(session, inbox, rid, "err", err_ranges, end.ends)
    return ExecOutcome(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_s=duration,
        timed_out=timed_out,
        truncated=truncated or out_gapped or err_gapped,
    )


def _plan(ends: Mapping[str, int], budget: int) -> tuple[list[tuple[int, int]], ...]:
    """Which byte ranges to fetch: everything, or head and tail when over budget."""
    planned = []
    budgets = [budget, budget] if ends["out"] + ends["err"] <= budget else [budget // 2] * 2
    for stream, stream_budget in zip(("out", "err"), budgets, strict=True):
        end = ends[stream]
        if end <= stream_budget:
            planned.append([(0, end)])
        else:
            half = stream_budget // 2
            planned.append([(0, half), (end - half, end)])
    return tuple(planned)


async def _read_stream(
    session: Session,
    inbox: Inbox,
    rid: str,
    stream: str,
    ranges: Sequence[tuple[int, int]],
    ends: Mapping[str, int],
) -> tuple[bytes, bool]:
    """Read the planned ranges of one stream; the env never sends bytes twice into the result."""
    parts: list[bytes] = []
    gapped = False
    for start, stop in ranges:
        chunks = Chunks(start)
        while chunks.held < stop:
            window = min(stop, chunks.held + WINDOW_MAX)
            await session.request(
                {
                    "k": "read",
                    "rid": rid,
                    "stream": stream,
                    "off": chunks.held,
                    "max": window - chunks.held,
                }
            )
            while chunks.held < window:
                item = await inbox.get()
                match item:
                    case PathReset():
                        break  # re-request from the offset held on the new path
                    case Control(header=control):
                        # After a control-flow reset the env re-sends the final job event;
                        # it is not stream data, and a different end offset is a regression.
                        if control.get("k") == "job" and control.get("rid") == rid:
                            if control.get("state") in ("exited", "reclaimed") and end_offsets(
                                control
                            ) != dict(ends):
                                raise SessionLost(
                                    "causality", "the job's end offsets changed between events"
                                )
                            continue
                        answer_control(item, kind="data", rid=rid)
                        raise SessionLost("protocol", "read answered with a control frame")
                    case Data(frame=frame):
                        header = frame.header
                        if str_field(header, "ch") != stream:
                            raise SessionLost("protocol", "job output carries another channel")
                        if flag(header, "reclaimed"):
                            return b"".join(parts), True
                        gap = gap_range(header)
                        if gap is not None:
                            if int_field(header, "off") != chunks.held or gap[0] != chunks.held:
                                raise SessionLost("protocol", "gap does not start where we are")
                            if gap[1] > ends[stream]:
                                raise SessionLost("causality", "gap ends beyond the job's end")
                            # A gap ends a contiguous segment: keep its bytes and resume after.
                            parts.append(bytes(chunks.data))
                            chunks = Chunks(min(gap[1], stop))
                            gapped = True
                            continue
                        chunks.accept(int_field(header, "off"), frame.payload)
                        if chunks.held > ends[stream]:
                            raise SessionLost(
                                "causality", "env sent output beyond the job's end offset"
                            )
                        if flag(header, "eof") and chunks.held != ends[stream]:
                            raise SessionLost(
                                "causality",
                                f"env's {stream} ends at {chunks.held}, the job recorded "
                                f"{ends[stream]}: offsets we hold exceed the env's length",
                            )
        parts.append(bytes(chunks.data))
    return b"".join(parts), gapped
