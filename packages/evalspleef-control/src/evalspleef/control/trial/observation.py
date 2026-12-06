"""Observing a round: evaluate, fold the result into defects and cheat signals, plan what follows."""

from __future__ import annotations

from dataclasses import dataclass

from evalspleef.core.events import EventType
from evalspleef.core.feedback import FeedbackDecision
from evalspleef.core.models import DefectProgress, FeedbackLevel
from evalspleef.core.state import TerminalDecision, evaluate_terminal
from evalspleef.spi.runner import StopReason

from .attempt import Attempt
from .deadlines import DeadlineExceeded, race
from .errors import EvaluationTimeout
from .types import CheatSignal, EvaluationResult


@dataclass(frozen=True)
class Plan:
    terminal: TerminalDecision | None
    feedback: FeedbackDecision | None
    cannot_continue: bool


class Observation:
    """Runs the evaluator for a round and records what it saw."""

    def __init__(self, attempt: Attempt) -> None:
        self.attempt = attempt

    async def evaluate(self, round_no: int, *, final: bool) -> EvaluationResult:
        attempt = self.attempt
        try:
            return await race(
                attempt.owner.clock,
                attempt.owner.evaluator.evaluate(attempt.ctx, round_no, final),
                attempt.budget.max_observe_s,
            )
        except DeadlineExceeded:
            raise EvaluationTimeout(
                f"{'verification' if final else 'observation'} exceeded "
                f"{attempt.budget.max_observe_s} s"
            ) from None

    async def observed(self, round_no: int, result: EvaluationResult) -> None:
        """Fold one observation into the defect tracker and the event log."""
        attempt = self.attempt
        self._track(round_no, result)
        await attempt.journal.emit(
            EventType.HARDGATE_RESULT,
            {
                "round": round_no,
                "passed": result.hard_gates_passed,
                "gates": [gate.to_dict() for gate in result.hard_gates],
            },
        )
        if result.artifacts:
            attempt.artifacts = list(result.artifacts)
            await attempt.journal.emit(
                EventType.EVIDENCE_COLLECTED,
                {
                    "round": round_no,
                    "artifacts": [
                        {"path": a.path, "sha256": a.sha256, "size_bytes": a.size_bytes}
                        for a in result.artifacts
                    ],
                },
            )
        await self.note_cheat(round_no, result.cheat_signals)

    async def note_cheat(self, label: int | str, signals: tuple[CheatSignal, ...]) -> None:
        """Record cheat signals not seen before and open one incident for them."""
        cheat = self.attempt.cheat
        fresh = [signal for signal in signals if signal not in cheat]
        if not fresh:
            return
        cheat.extend(fresh)
        await self.attempt.journal.emit(
            EventType.INCIDENT_OPENED,
            {
                "kind": "cheat",
                "round": label,
                "signals": [
                    {"kind": s.kind, "detail": s.detail, "evidence_uri": s.evidence_uri}
                    for s in fresh
                ],
            },
        )

    def _track(self, round_no: int, result: EvaluationResult) -> None:
        attempt = self.attempt
        tracker = attempt.tracker
        active = {defect.rubric_item_id for defect in tracker.active_defects()}
        # An inconclusive item keeps an existing defect alive; it never opens a new one.
        failing = [
            *result.failing_item_ids,
            *(item for item in result.inconclusive_item_ids if item in active),
        ]
        evidence = {
            item.item_id: item.evidence
            for item in result.rubric
            if item.verdict == "fail" and item.evidence
        }
        tracker.observe(
            round_no, failing, evidence=evidence, partial_item_ids=result.partial_item_ids
        )
        attempt.last_failing = set(failing)
        if attempt.history:
            last = attempt.history[-1]
            if last.defect_ids and last.made_progress is None:
                defect = tracker.get(last.defect_ids[0])
                last.progress = defect.progress.value
                last.made_progress = defect.progress is not DefectProgress.NONE

    def plan(self, result: EvaluationResult, stop_reason: StopReason) -> Plan:
        """The terminal decision of PRD B.4 or, failing that, the next feedback message."""
        attempt = self.attempt
        usage, budget = attempt.usage, attempt.budget
        exhausted = bool(usage.exhausted_reasons(budget))
        decision = attempt.ladder.next_decision(attempt.tracker, attempt.history, budget, usage)
        if (
            decision is None
            and not exhausted
            and stop_reason in (StopReason.IDLE, StopReason.COMPLETED)
            and usage.nudges < budget.max_nudges
        ):
            # Nothing the user could point at: the generic "go on" nudge, counted as F0.
            decision = FeedbackDecision(
                level=FeedbackLevel.F0,
                defect_id=None,
                allowed_fields=frozenset(),
                reason="no defect to report; generic nudge",
            )
        cannot_continue = stop_reason is StopReason.LOOP_DETECTED or (
            decision is None and not exhausted
        )
        terminal = evaluate_terminal(
            cheat_detected=bool(attempt.cheat),
            hard_gates_passed=result.hard_gates_passed,
            has_unresolved_blocking_defect=bool(attempt.tracker.blocking_open()),
            budget_exhausted=exhausted,
            cannot_continue=cannot_continue,
        )
        return Plan(terminal, decision, cannot_continue)
