"""How an attempt ends outside a grade: manual-review pause, failure, invalidation and teardown."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable
from typing import Any

from evalspleef.core.events import EventType
from evalspleef.core.grade_inputs import GradingInputs
from evalspleef.core.state import IllegalTransition, evaluate_terminal, event_path_for_terminal
from evalspleef.spi.errors import SpleefError

from ..batch.executor import TrialOutcome
from .attempt import Attempt
from .errors import classify_error
from .interrupts import ManualWindowExpired
from .resume import RESUME_KEY, PausedVerification


class Terminal:
    """The terminal transitions of an attempt and the cleanup that always follows it."""

    def __init__(self, attempt: Attempt) -> None:
        self.attempt = attempt

    async def pause(
        self,
        reasons: list[str],
        *,
        inputs: GradingInputs | None = None,
        resume: PausedVerification | None = None,
    ) -> TrialOutcome:
        """Send the attempt to the manual queue; ``resume`` lets a human verify it again."""
        attempt = self.attempt
        payload: dict[str, Any] = {
            "kind": "manual_review",
            "reasons": reasons,
            "cost": attempt.usage.cost.to_dict(),
        }
        if inputs is not None:
            payload["inputs"] = inputs.to_dict()
        if resume is not None:
            payload[RESUME_KEY] = resume.to_payload()
        await attempt.journal.advance("pause", EventType.INCIDENT_OPENED, payload)
        return TrialOutcome(
            "paused_manual", record=attempt.record_dict(), reason="; ".join(reasons)
        )

    async def invalid_notice(self, reason: str) -> None:
        if self.attempt.owner.owns_terminal_events:
            await self.attempt.journal.emit(
                EventType.TRIAL_INVALIDATED,
                {"outcome": "invalid", "reason": reason, "retry": False},
            )

    async def expire_manual(self, exc: ManualWindowExpired) -> TrialOutcome:
        """P5: an interrupt outlived its window; the attempt is invalid, teardown destroys the
        sandbox it kept."""
        attempt = self.attempt
        if attempt.agent_runner is not None:
            await attempt.agent_runner.stop()
        decision = evaluate_terminal(manual_interrupt_expired=True)
        assert decision is not None
        for event in event_path_for_terminal(attempt.machine, decision):
            await attempt.journal.advance(
                event,
                EventType.INCIDENT_OPENED,
                {"kind": "manual_timeout", "code": decision.code, "reason": exc.message},
            )
        await self.invalid_notice(exc.message)
        return TrialOutcome("invalid", record=attempt.record_dict(), reason=exc.message)

    async def fail(self, exc: Exception) -> TrialOutcome:
        """Map an exception to ``failed_infra`` or ``invalid``; the event records the cause."""
        attempt = self.attempt
        machine, journal = attempt.machine, attempt.journal
        verdict = classify_error(exc)
        message = exc.message if isinstance(exc, SpleefError) else str(exc)
        reason = f"{type(exc).__name__}: {message}"
        payload = {
            "kind": "trial_error",
            "exception": type(exc).__name__,
            "message": message,
            "error_class": verdict.error_class,
            "disposition": verdict.disposition,
            "outcome": verdict.status,
        }
        # observing and awaiting_feedback have no failed_infra transition in the table: the
        # observation cannot continue, so it ends and the trial fails from verifying.
        if (
            verdict.status == "failed_infra"
            and not machine.can("fail_infra")
            and machine.can("finish")
        ):
            await journal.advance(
                "finish", EventType.INCIDENT_OPENED, {**payload, "kind": "observation_aborted"}
            )
        if verdict.status == "failed_infra" and machine.can("fail_infra"):
            await journal.advance("fail_infra", EventType.INCIDENT_OPENED, payload)
        else:
            await journal.emit(EventType.INCIDENT_OPENED, payload)
            if verdict.status == "invalid":
                await self._invalidate(reason)
        if attempt.owner.owns_terminal_events:
            notice = {
                "outcome": verdict.status,
                "reason": reason,
                "retry": verdict.status == "failed_infra",
            }
            if machine.can("invalidate"):
                await journal.advance("invalidate", EventType.TRIAL_INVALIDATED, notice)
            else:
                await journal.emit(EventType.TRIAL_INVALIDATED, notice)
        return TrialOutcome(verdict.status, reason=reason, error_class=verdict.error_class)

    async def _invalidate(self, reason: str) -> None:
        attempt = self.attempt
        decision = evaluate_terminal(isolation_failed=True)
        assert decision is not None
        try:
            for event in event_path_for_terminal(attempt.machine, decision):
                await attempt.journal.advance(
                    event, EventType.INCIDENT_OPENED, {"kind": "invalidated", "reason": reason}
                )
        except IllegalTransition:
            return

    async def teardown(self) -> None:
        """Stop the agent, revoke the key and, when the runner owns them, destroy the sandboxes."""
        attempt = self.attempt
        owner, journal = attempt.owner, attempt.journal
        ok = True
        if owner.owns_terminal_events:
            await journal.emit(EventType.TEARDOWN_STARTED, {"lease_id": attempt.agent.lease_id})
        if attempt.agent_runner is not None:
            ok &= await self._guarded("stop agent runner", attempt.agent_runner.stop())
        if attempt.key is not None:
            ok &= await self._guarded(
                "revoke trial key", owner.gateway.revoke_key(attempt.key.key_id)
            )
        if owner.owns_terminal_events:
            seen: set[str] = set()
            for handle in (attempt.agent, attempt.leases.agent, attempt.leases.verifier):
                if handle is not None and handle.lease_id not in seen:
                    seen.add(handle.lease_id)
                    ok &= await self._guarded(
                        f"destroy {handle.role} sandbox", handle.sandbox.destroy()
                    )
            await journal.emit(EventType.TEARDOWN_COMPLETED, {"ok": ok})
        if attempt.scratch_created:
            await asyncio.to_thread(shutil.rmtree, attempt.scratch, ignore_errors=True)

    async def _guarded(self, step: str, work: Awaitable[object]) -> bool:
        try:
            await work
        except Exception as exc:  # teardown goes on; the failure is recorded as an event
            await self.attempt.journal.emit(
                EventType.INCIDENT_OPENED,
                {
                    "kind": "teardown_error",
                    "step": step,
                    "exception": type(exc).__name__,
                    "message": str(exc),
                },
            )
            return False
        return True
