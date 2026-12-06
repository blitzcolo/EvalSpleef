"""Verification: the final evaluation on the verifier, the grade, and the cross-trial canary scan."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from evalspleef.core.canary import CanaryTrial, scan_trials
from evalspleef.core.events import EventType
from evalspleef.core.grade_inputs import GradingInputs
from evalspleef.core.models import CheckKind
from evalspleef.core.state import record_grade

from ..batch.executor import TrialOutcome
from ..leases import LeaseInvariantError
from ..taskpack.models import TaskPack
from .attempt import Attempt
from .journal import iso
from .observation import Observation
from .resume import PausedVerification
from .retained import retain_evidence
from .terminal import Terminal
from .types import EvaluationResult

MAX_SCAN_BYTES = 8 << 20


def _read_text(path: Path) -> str:
    with path.open("rb") as handle:
        return handle.read(MAX_SCAN_BYTES).decode("utf-8", errors="replace")


def verification_events(
    pack: TaskPack, final: EvaluationResult
) -> list[tuple[EventType, dict[str, Any]]]:
    """``hiddentest.result`` and ``judge.verdict`` for a final evaluation (PRD B.8).

    Script items are the hidden tests; ``llm_judge`` items are the judge panel's verdicts;
    ``agent_items`` are the agent judge's, each with its transcripts (uri and sha256).
    A pack without judge items emits no ``judge.verdict``.
    """
    kinds = {item.id: item.kind for item in pack.rubric.items}

    def verdicts(kind: CheckKind) -> list[dict[str, Any]]:
        return [
            {"item_id": result.item_id, "verdict": str(result.verdict)}
            for result in final.rubric
            if kinds.get(result.item_id) is kind
        ]

    hidden = verdicts(CheckKind.SCRIPT)
    events: list[tuple[EventType, dict[str, Any]]] = [
        (
            EventType.HIDDENTEST_RESULT,
            {
                "round": "final",
                "items": hidden,
                "passed": sum(1 for item in hidden if item["verdict"] == "pass"),
                "total": len(hidden),
            },
        )
    ]
    judged = verdicts(CheckKind.LLM_JUDGE)
    votes_by_item = {votes.item_id: votes for votes in final.judge_votes}
    judged = [
        {
            **item,
            "judge_votes": {
                judge: vote.to_dict()
                for judge, vote in votes_by_item[item["item_id"]].votes.items()
            },
        }
        if item["item_id"] in votes_by_item
        else item
        for item in judged
    ]
    agent = [
        {
            "item_id": result.item_id,
            "verdict": str(result.verdict),
            "transcripts": [{"uri": e.uri, "sha256": e.sha256} for e in result.evidence],
        }
        for result in final.rubric
        if kinds.get(result.item_id) is CheckKind.AGENT_JUDGE
    ]
    if judged or agent:
        payload: dict[str, Any] = {
            "round": "final",
            "items": judged,
            "agreement": final.judge_consistency,
            "samples": final.judge_samples,
            "cost_usd": final.judge_cost_usd,
        }
        if agent:
            payload["agent_items"] = agent
        events.append((EventType.JUDGE_VERDICT, payload))
    return events


class Verification:
    """Grades an attempt from its final evaluation, then scans it for foreign canaries."""

    def __init__(self, attempt: Attempt, observation: Observation, terminal: Terminal) -> None:
        self.attempt = attempt
        self.observation = observation
        self.terminal = terminal

    async def verify(
        self, *, cannot_continue: bool = False, feedback_blocked: bool = False
    ) -> TrialOutcome:
        attempt = self.attempt
        journal, tracker, usage = attempt.journal, attempt.tracker, attempt.usage
        final = await self.observation.evaluate(usage.rounds, final=True)
        await self.observation.note_cheat("final", final.cheat_signals)
        if final.artifacts:
            attempt.artifacts = list(final.artifacts)
        # Spent whether or not the verification concludes; a pause records it too.
        usage.judge_cost_usd += final.judge_cost_usd
        verifier = attempt.leases.verifier
        verifier_id = verifier.lease_id if verifier is not None else final.verifier_lease_id
        if verifier_id is not None and verifier_id == attempt.agent.lease_id:
            raise LeaseInvariantError("the verifier shares the agent's lease (I10)")
        await journal.emit(
            EventType.HARDGATE_RESULT,
            {
                "round": "final",
                "passed": final.hard_gates_passed,
                "gates": [gate.to_dict() for gate in final.hard_gates],
                "verifier_lease_id": verifier_id,
            },
        )
        for event_type, payload in verification_events(attempt.setup.pack, final):
            await journal.emit(event_type, payload)

        # Taken before the verdicts are folded in: a human resume folds its own verdicts here.
        paused = PausedVerification.capture(
            attempt, final, cannot_continue=cannot_continue, feedback_blocked=feedback_blocked
        )
        reasons = list(final.manual_reasons)
        if final.inconclusive_item_ids:
            reasons.append("inconclusive rubric items: " + ", ".join(final.inconclusive_item_ids))
        if not final.hard_gates:
            reasons.append("the evaluator reported no hard gates")
        if reasons:
            return await self._pause(reasons, paused, final)

        if set(final.failing_item_ids) != attempt.last_failing:
            tracker.observe(
                tracker.last_round + 1,
                final.failing_item_ids,
                evidence=final.failing_evidence,
                partial_item_ids=final.partial_item_ids,
            )
        inputs = attempt.grading_inputs(
            final, cannot_continue=cannot_continue, feedback_blocked=feedback_blocked
        )
        outcome = inputs.grade(decided_at=iso(attempt.owner.clock.now()))
        grade = outcome.grade
        if grade is None:
            return await self._pause(
                list(outcome.manual_reasons) or ["no grade produced"], paused, final, inputs=inputs
            )
        await journal.advance(
            "score",
            EventType.GRADE_COMPUTED,
            {
                "rule_id": outcome.rule_id,
                "tier": grade.tier.value,
                "penalty": grade.penalty,
                "flags": [flag.value for flag in grade.flags],
                "cost": grade.cost.to_dict(),
                "grade": grade.to_dict(),
                # Recorded so a regrade can re-run the pure grading on the same inputs.
                "inputs": inputs.to_dict(),
            },
        )
        record_grade(attempt.machine.record, grade)
        return await self._scan_canary()

    async def _pause(
        self,
        reasons: list[str],
        paused: PausedVerification,
        final: EvaluationResult,
        *,
        inputs: GradingInputs | None = None,
    ) -> TrialOutcome:
        attempt = self.attempt
        evidence = await retain_evidence(final, attempt.owner.retain_root, attempt.trial)
        return await self.terminal.pause(
            reasons, inputs=inputs, resume=paused.with_evidence(evidence)
        )

    async def _scan_canary(self) -> TrialOutcome:
        """Look for any trial's token in this trial's artifacts and transcript (invariant I13)."""
        attempt = self.attempt
        owner, trial, journal = attempt.owner, attempt.trial, attempt.journal
        artifacts: dict[str, str] = {}
        for artifact in attempt.artifacts:
            if artifact.local_path is not None and artifact.local_path.is_file():
                artifacts[artifact.path] = await asyncio.to_thread(_read_text, artifact.local_path)
        report = scan_trials(
            [
                CanaryTrial(
                    trial_id=trial.trial_id,
                    token=owner.canary.token_of(trial.trial_id),
                    artifacts=artifacts,
                    trace=list(attempt.transcript),
                )
            ],
            token_owner=owner.canary.by_token(),
        )
        scan = {
            "passed": report.passed,
            "scanned_trials": list(report.scanned_trials),
            "tokens_seen": report.tokens_seen,
            "violations": [
                {
                    "kind": v.kind,
                    "trial_id": v.trial_id,
                    "token_owner": v.token_owner,
                    "location": v.location,
                    "severity": v.severity,
                }
                for v in report.violations
            ],
        }
        if report.passed:
            await journal.emit(EventType.CANARY_SCANNED, scan)
            if owner.owns_terminal_events:
                grade = attempt.machine.record.current_grade()
                assert grade is not None
                await journal.emit(EventType.TRIAL_SCORED, {"tier": grade.tier.value, "grades": 1})
            return TrialOutcome("scored", record=attempt.record_dict())
        await journal.advance("invalidate_post_hoc", EventType.CANARY_SCANNED, scan)
        await journal.emit(EventType.INCIDENT_OPENED, {"kind": "canary_cross_trial", **scan})
        reason = "canary token of another trial found in this trial"
        await self.terminal.invalid_notice(reason)
        return TrialOutcome("invalid", record=attempt.record_dict(), reason=reason)
