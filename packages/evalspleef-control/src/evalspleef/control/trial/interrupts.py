"""A human interrupt of a running trial and its resume (PRD appendix B.2, P5).

B.2 rows ``running -> paused_manual`` (人工中断; 保留沙箱 ≤30 min，超时转 invalid) and
``paused_manual -> running`` (人工恢复; 记录人工操作). The process that runs the trial owns
its sandbox and its agent session, so it is the only writer of these transitions: another
process asks by appending ``incident.opened`` with ``kind: pause_requested`` or
``kind: resume_requested`` (``spleef trials pause`` / ``trials resume --to running``), and
:class:`ManualRequests` follows the batch's event log to see them. No new listener exists.

While held, the agent is suspended with its session kept (``AgentRunner.interrupt``), the trial
key and the agent lease are extended by the window, and the trial's clocks stand still
(:class:`~.deadlines.Suspension`). A resume continues the same turn on the same sandbox and
endpoint; the window running out ends the attempt invalid (P5) and teardown destroys the
sandbox. A pause the carrier, the gateway or the runner cannot honour is refused with
``PolicyNotEnforceable`` and recorded, and the trial keeps running.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeVar

from evalspleef.core.events import EventType
from evalspleef.core.models import TrialState
from evalspleef.spi.errors import PolicyNotEnforceable, SpleefError
from evalspleef.spi.gateway import TrialKey
from evalspleef.spi.runner import AgentRunner

from ..events import EventStore
from .journal import iso
from .resume import OPERATOR

if TYPE_CHECKING:
    from .attempt import Attempt

__all__ = [
    "MANUAL_INTERRUPT",
    "MANUAL_WINDOW_S",
    "PAUSE_REFUSED",
    "PAUSE_REQUESTED",
    "RESUME_REQUESTED",
    "Interruption",
    "ManualRequest",
    "ManualRequests",
    "ManualWindowExpired",
]

T = TypeVar("T")
ExtendLease = Callable[[int], Awaitable[float]]
"""Moves the agent lease's lifetime that many seconds later (``TrialLeases.extend_agent``)."""

MANUAL_WINDOW_S = 1800
"""P5: a manually interrupted trial not resumed within 30 minutes is invalid."""

PAUSE_REQUESTED = "pause_requested"
RESUME_REQUESTED = "resume_requested"
PAUSE_REFUSED = "pause_refused"
MANUAL_INTERRUPT = "manual_interrupt"
MANUAL_RESUME = "manual_resume"


@dataclass(frozen=True)
class ManualRequest:
    """A pause or resume someone asked for: who, why, and the event that asked."""

    event_id: str
    reviewer: str
    reason: str


class ManualWindowExpired(SpleefError):
    """The trial stayed interrupted for the whole window without a resume (P5).

    No B.6 error class: the attempt is invalid because nobody resumed it, not by a fault.
    """


class ManualRequests:
    """The pause and resume requests appended for one trial, in order.

    Follows the batch's whole stream with its own cursor (per-batch sequence numbers) and
    filters by trial. A follow ends after ``wait_s`` without a new event and starts again, so
    a store that cannot notify across processes (JSONL) is re-read at that pace.
    """

    def __init__(
        self, events: EventStore, batch_id: str, trial_id: str, *, wait_s: float = 1.0
    ) -> None:
        self.events = events
        self.batch_id = batch_id
        self.trial_id = trial_id
        self.wait_s = wait_s
        self.pauses: asyncio.Queue[ManualRequest] = asyncio.Queue()
        self.resumes: asyncio.Queue[ManualRequest] = asyncio.Queue()

    async def follow(self) -> None:
        """Queue every request appended from now on; runs until cancelled."""
        cursor = len(await self.events.read(self.batch_id))
        while True:
            async for event in self.events.subscribe(
                self.batch_id, after_seq=cursor, wait_s=self.wait_s
            ):
                cursor += 1
                if event.trial_id != self.trial_id:
                    continue
                payload = event.payload
                request = ManualRequest(
                    event.event_id, str(payload.get("reviewer", "")), str(payload.get("reason", ""))
                )
                kind = payload.get("kind")
                if kind == PAUSE_REQUESTED:
                    self.pauses.put_nowait(request)
                elif kind == RESUME_REQUESTED and payload.get("to") == str(TrialState.RUNNING):
                    self.resumes.put_nowait(request)
            # A follow also ends quietly when the store closes; this read raises then, instead
            # of following again at once in a loop that never yields.
            await self.events.read(self.batch_id, after_seq=cursor)


class Interruption:
    """Holds the attempt while a human has interrupted it; one per attempt."""

    def __init__(self, attempt: Attempt, requests: ManualRequests) -> None:
        self.attempt = attempt
        self.requests = requests

    async def guard(self, work: Awaitable[T]) -> T:
        """Await an agent turn, holding it whenever a pause is requested meanwhile."""
        job = asyncio.ensure_future(work)
        pause: asyncio.Future[ManualRequest] | None = None
        try:
            while True:
                pause = asyncio.ensure_future(self.requests.pauses.get())
                await asyncio.wait({job, pause}, return_when=asyncio.FIRST_COMPLETED)
                if not pause.done():
                    return job.result()
                request = pause.result()
                pause = None
                await self._hold(request)  # the turn stays pending with the suspended agent
        finally:
            if pause is not None:
                pause.cancel()
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    def _holdable(self) -> tuple[AgentRunner, TrialKey, ExtendLease] | str:
        """What a hold needs, or why a pause cannot be honoured (B.2: the sandbox and the key
        must outlast it, and the agent must keep its session)."""
        attempt = self.attempt
        runner, key, extend = attempt.agent_runner, attempt.key, attempt.leases.extend_agent
        reasons = []
        if runner is None or not runner.supports_interrupt:
            reasons.append("the agent runner cannot suspend a turn and keep its session")
        if key is None or not attempt.owner.gateway.supports_key_extension:
            reasons.append("the gateway cannot extend the trial key")
        if extend is None:
            reasons.append("the carrier cannot extend the agent sandbox's lifetime")
        elif attempt.agent is not attempt.leases.agent:
            reasons.append("the agent runs on a replacement sandbox the trial cannot extend")
        if runner is None or key is None or extend is None or reasons:
            return "; ".join(reasons)
        return runner, key, extend

    async def _hold(self, request: ManualRequest) -> None:
        attempt = self.attempt
        journal, owner = attempt.journal, attempt.owner
        holdable = self._holdable()
        if isinstance(holdable, str):
            await journal.emit(
                EventType.INCIDENT_OPENED,
                {
                    "kind": PAUSE_REFUSED,
                    "request_id": request.event_id,
                    "error": PolicyNotEnforceable.__name__,
                    "message": holdable,
                },
            )
            return
        runner, key, extend = holdable
        window = owner.manual_window_s
        try:
            attempt.key = await owner.gateway.extend_key(
                key.key_id, expires_at=iso(_epoch(key.expires_at) + window)
            )
            await extend(window)
        except Exception as exc:
            # A hold that cannot be set up is a refusal, never a trial failure: the agent
            # is still running exactly as before the request (PRD B.2, PolicyNotEnforceable).
            await journal.emit(
                EventType.INCIDENT_OPENED,
                {
                    "kind": PAUSE_REFUSED,
                    "request_id": request.event_id,
                    "error": type(exc).__name__,
                    "message": str(exc),
                },
            )
            return
        while not self.requests.resumes.empty():  # a resume asked before this pause is stale
            self.requests.resumes.get_nowait()
        await runner.interrupt()
        attempt.suspension.hold()
        await journal.advance(
            "pause",
            EventType.INCIDENT_OPENED,
            {
                "kind": MANUAL_INTERRUPT,
                "reviewer": request.reviewer,
                "reason": request.reason,
                "request_id": request.event_id,
                "window_s": window,
                "resume_by": iso(owner.clock.now() + window),
                "key_expires_at": attempt.key.expires_at,
            },
            actor=OPERATOR,
        )
        resume = asyncio.ensure_future(self.requests.resumes.get())
        timer = asyncio.ensure_future(owner.clock.sleep(window))
        try:
            await asyncio.wait({resume, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
            if not resume.done():
                resume.cancel()
        if not resume.done():
            raise ManualWindowExpired(
                f"interrupted {window} s without a resume (P5)", detail={"window_s": window}
            )
        accepted = resume.result()
        await journal.advance(
            "resume_running",
            EventType.INCIDENT_OPENED,
            {
                "kind": MANUAL_RESUME,
                "reviewer": accepted.reviewer,
                "reason": accepted.reason,
                "request_id": accepted.event_id,
            },
            actor=OPERATOR,
        )
        attempt.suspension.release()
        attempt.heartbeat.beat()
        await runner.resume()


def _epoch(stamp: str) -> float:
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()
