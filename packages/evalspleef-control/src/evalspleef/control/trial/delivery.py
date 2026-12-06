"""Feedback delivery: write a message, leak-check it (rewriting up to three times), hand it over."""

from __future__ import annotations

from typing import Literal

from evalspleef.core.events import EventType
from evalspleef.core.feedback import (
    FeedbackDecision,
    FeedbackRound,
    FeedbackValidation,
    build_feedback_record,
    consume_decision,
    validate_feedback_message,
)
from evalspleef.core.models import FeedbackLevel

from .attempt import Attempt
from .journal import iso

MAX_LEAK_REWRITES = 3

Delivery = Literal["sent", "blocked", "unavailable"]


class FeedbackDelivery:
    """Turns a feedback decision into a delivered (or blocked) user message."""

    def __init__(self, attempt: Attempt) -> None:
        self.attempt = attempt

    def _validate(self, decision: FeedbackDecision, text: str) -> FeedbackValidation:
        if not text.strip():
            return FeedbackValidation(ok=False, reason="empty message")
        ids = () if decision.defect_id is None else (decision.defect_id,)
        return validate_feedback_message(
            level=decision.level,
            defect_ids=ids,
            text=text,
            checker=self.attempt.owner.leak_checker,
        )

    async def deliver(self, decision: FeedbackDecision) -> tuple[Delivery, str]:
        """Write, leak-check (rewriting up to three times) and hand over one feedback message."""
        attempt = self.attempt
        owner, writer, usage = attempt.owner, attempt.writer, attempt.usage
        nudge = decision.level is FeedbackLevel.F0
        text = writer.nudge(usage.nudges) if nudge else writer.compose(decision)
        if not text.strip():
            return "unavailable", ""
        index = len(attempt.feedback_records) + 1
        await attempt.journal.emit(
            EventType.FEEDBACK_DECIDED, {"feedback_index": index, "decision": decision.to_dict()}
        )
        rewrites = 0
        check = self._validate(decision, text)
        while not check.ok and rewrites < MAX_LEAK_REWRITES:
            rewrites += 1
            text = writer.rewrite(text, check.violations)
            check = self._validate(decision, text)
        record = build_feedback_record(
            trial_id=attempt.trial.trial_id,
            feedback_index=index,
            decision=decision,
            text=text,
            template_id=f"{decision.level.value}-{'PERSONA' if nudge else 'PACK-TEXT'}",
            decided_at=iso(owner.clock.now()),
            budget=attempt.budget,
            usage=usage,
            checker=owner.leak_checker,
            rewrite_count=rewrites,
            blocked=not check.ok,
        )
        if check.ok:
            # core marks rewrite_count == 3 as blocked; a third rewrite that passes is deliverable.
            record.leak_check.update(final_action="send", passed=True)
        attempt.feedback_records.append(record)
        leak_payload = {"feedback_index": index, "leak_check": record.leak_check}
        if not check.ok:
            await attempt.journal.advance(
                "feedback_blocked", EventType.FEEDBACK_LEAKCHECK, leak_payload
            )
            return "blocked", text
        await attempt.journal.emit(EventType.FEEDBACK_LEAKCHECK, leak_payload)
        if decision.defect_id is not None:
            attempt.tracker.mark_feedback(decision.defect_id, decision.level)
        consume_decision(usage, decision)
        attempt.history.append(
            FeedbackRound(
                round_no=len(attempt.history) + 1,
                level=decision.level,
                defect_ids=() if decision.defect_id is None else (decision.defect_id,),
                text=text,
            )
        )
        await attempt.journal.advance(
            "deliver", EventType.FEEDBACK_SENT, {"feedback": record.to_dict()}
        )
        return "sent", text
