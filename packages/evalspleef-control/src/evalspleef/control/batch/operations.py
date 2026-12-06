"""Operator actions on finished trials: regrade, void and manual resolution (PRD appendix B.6/B.7).

Every action appends events first and then updates the projections, so the
event log stays authoritative (AGENTS.md rule 6):

* ``regrade`` re-runs the pure grading on the inputs recorded with the first
  grade and appends a new grade version; the agent is not run again.
* ``void`` walks the legal path to ``invalid`` (a scored trial is invalidated
  post hoc), one event per transition.
* ``resolve`` records a human decision: a paused trial resumes verification
  and is scored with the human grade; a scored trial gets an overriding version.
* ``resume_verifying`` resumes a trial paused in verifying: the trial package verifies
  its retained evidence again in a fresh verifier sandbox and grades it.
* ``expire_paused`` invalidates trials whose manual interrupt of a running trial outlived
  the intervention window (P5, docs/02 section 6); a pause from verifying waits for a human.
* ``close_aborted`` invalidates the trials an aborted batch run left unfinished.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from evalspleef.core.events import EventEnvelope, EventType, new_event_id
from evalspleef.core.grade_inputs import GradingInputs
from evalspleef.core.models import (
    Cost,
    DecidedBy,
    Decision,
    Grade,
    GradeStatus,
    HumanOverride,
    RuleId,
    Tier,
    TrialState,
    Validity,
)
from evalspleef.core.state import IllegalTransition, evaluate_terminal, event_path_for_terminal

from ..environment import sandbox_record, with_sandbox
from ..events import EventStore, replay_trial_machine
from ..ledger import CostEntry, CostKind, CostLedger
from ..store.repos import GradeRepository, TrialRepository
from ..store.rows import GradeRow, TrialRow
from ..trial.interrupts import PAUSE_REQUESTED, RESUME_REQUESTED
from ..trial.resume import ManualDecision, PausedVerification
from ..trial.retained import RetainedEvidence
from .executor import TrialOutcome

__all__ = ["OperationRefused", "TrialOperations", "recorded_inputs"]

_ACTOR = "operator"
MANUAL_PAUSE_LIMIT_S = 1800
"""P5: a trial paused for a human for 30 minutes without a decision is invalid (docs/02 6)."""


_INTERRUPTIBLE = (TrialState.RUNNING, TrialState.OBSERVING, TrialState.AWAITING_FEEDBACK)
"""A request made while the trial observes or waits for feedback lands at its next turn."""

_SETTLED_VALIDITY = {
    TrialState.SCORED: Validity.VALID,
    TrialState.INVALID: Validity.INVALID,
    TrialState.PAUSED_MANUAL: Validity.MANUAL,
}

Reverify = Callable[[TrialRow, PausedVerification, RetainedEvidence], Awaitable[TrialOutcome]]
"""Runs the resumed verification of a paused trial on its retained evidence."""


def _instant(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class OperationRefused(Exception):
    """The trial's state or history does not allow the requested action."""


@dataclass
class TrialOperations:
    events: EventStore
    trials: TrialRepository
    grades: GradeRepository
    now: Callable[[], str]
    ledger: CostLedger | None = None
    owner_alive: Callable[[str], Awaitable[bool]] | None = None
    """Whether a batch's owning process still holds its owner lease. While it does, that
    process enforces the window of its interrupted trials itself and ``expire_paused`` leaves
    them alone, so the transition has one writer."""
    """Books the judge spend of a resumed verification, as the batch driver books a trial's."""

    async def regrade(self, batch_id: str, trial_id: str, *, reason: str) -> GradeRow:
        row, log = await self._load(batch_id, trial_id)
        if row.state != str(TrialState.SCORED):
            raise OperationRefused(f"{trial_id} is {row.state}; only a scored trial is regraded")
        inputs = recorded_inputs(log)
        if inputs is None:
            raise OperationRefused(f"{trial_id} has no recorded grading inputs to regrade from")
        outcome = inputs.grade(decided_at=self.now())
        if outcome.grade is None:
            reasons = "; ".join(outcome.manual_reasons) or "no grade produced"
            raise OperationRefused(f"{trial_id} now needs a human decision: {reasons}")
        grade = outcome.grade
        grade.manual_notes = f"regrade: {reason}"
        stored = await self._append_grade(row, grade, rule_id=outcome.rule_id)
        await self._emit(
            row,
            EventType.GRADE_COMPUTED,
            {
                "regrade": True,
                "reason": reason,
                "rule_id": outcome.rule_id,
                "tier": stored.tier,
                "penalty": grade.penalty,
                "grade": dict(stored.payload),
                "inputs": inputs.to_dict(),
            },
        )
        return stored

    async def void(self, batch_id: str, trial_id: str, *, reason: str) -> TrialState:
        row, log = await self._load(batch_id, trial_id)
        machine = replay_trial_machine(log, trial_id=trial_id)
        if machine.state is TrialState.INVALID:
            raise OperationRefused(f"{trial_id} is already invalid")
        decision = evaluate_terminal(isolation_failed=True)
        assert decision is not None
        try:
            path = event_path_for_terminal(machine, decision)
        except IllegalTransition as exc:
            raise OperationRefused(f"{trial_id} cannot be voided from {machine.state}") from exc
        for position, event in enumerate(path):
            before = machine.state
            after = machine.apply(event, note=reason)
            last = position == len(path) - 1
            await self._emit(
                row,
                EventType.TRIAL_INVALIDATED if last else EventType.INCIDENT_OPENED,
                {
                    "transition": {"event": event, "from": before.value, "to": after.value},
                    "kind": "voided",
                    "reason": reason,
                    "retry": False,
                },
            )
        await self.trials.upsert(
            replace(
                row, state=str(machine.state), validity=str(Validity.INVALID), updated_at=self.now()
            )
        )
        await _discard_evidence(log)
        return machine.state

    async def resume_verifying(
        self, batch_id: str, trial_id: str, decision: ManualDecision, reverify: Reverify
    ) -> TrialRow:
        """Resume a trial paused in verifying (B.2 ``paused_manual -> verifying``, 人工恢复).

        The guard is the human decision (reviewer and reason, recorded in the resume event)
        and evidence that still matches what the pause retained. ``reverify`` appends the
        trial's events; this method then projects the row and the grade from the log.
        """
        if len(decision.reason) < 8:
            raise OperationRefused("a human decision needs a reason of at least 8 characters")
        row, log = await self._load(batch_id, trial_id)
        machine = replay_trial_machine(log, trial_id=trial_id)
        if machine.state is not TrialState.PAUSED_MANUAL:
            raise OperationRefused(f"{trial_id} is {machine.state}; only a paused trial resumes")
        origin = paused_from(log)
        if origin is not TrialState.VERIFYING:
            raise OperationRefused(
                f"{trial_id} was paused from {origin}; only a pause in verifying resumes into "
                "verifying"
            )
        paused = PausedVerification.from_log(log)
        if paused is None or paused.evidence is None:
            raise OperationRefused(
                f"{trial_id} kept no evidence when it paused; decide it with `trials resolve` "
                "or `trials void`"
            )
        evidence = paused.evidence
        changed = await asyncio.to_thread(evidence.changed)
        if changed:
            raise OperationRefused(
                f"the retained evidence of {trial_id} changed since the pause: "
                + ", ".join(changed[:5])
            )
        outcome = await reverify(row, paused, evidence)
        log = await self.events.read(row.batch_id, trial_id=trial_id)
        state = replay_trial_machine(log, trial_id=trial_id).state
        if outcome.status == "scored":
            grades = list((outcome.record or {}).get("grades") or ())
            for grade in grades:
                await self._append_recorded_grade(row, grade)
            await self._emit(
                row,
                EventType.TRIAL_SCORED,
                {"tier": str(grades[-1]["tier"]) if grades else None, "grades": len(grades)},
            )
        elif outcome.status == "invalid":
            await self._emit(
                row,
                EventType.TRIAL_INVALIDATED,
                {"outcome": outcome.status, "reason": outcome.reason, "retry": False},
            )
        await self._book_resumed_spend(row, paused, outcome, log)
        updated = replace(
            row,
            state=str(state),
            validity=str(_SETTLED_VALIDITY[state]),
            updated_at=self.now(),
            extensions=_with_latest_verifier(row.extensions, log),
        )
        await self.trials.upsert(updated)
        if state is not TrialState.PAUSED_MANUAL:
            await asyncio.to_thread(evidence.discard)
        return updated

    async def request_pause(self, batch_id: str, trial_id: str, decision: ManualDecision) -> int:
        """Ask the batch process running the trial to interrupt it (B.2 人工中断).

        Only that process holds the sandbox and the agent session, so it makes the transition;
        this appends the request and returns its stream position, after which the reply (the
        ``pause`` transition or ``pause_refused``) follows.
        """
        row, log = await self._live_trial(batch_id, trial_id, decision)
        state = replay_trial_machine(log, trial_id=trial_id).state
        if state not in _INTERRUPTIBLE:
            raise OperationRefused(f"{trial_id} is {state}; only a running trial is interrupted")
        return await self._ask(row, PAUSE_REQUESTED, decision)

    async def request_resume_running(
        self, batch_id: str, trial_id: str, decision: ManualDecision
    ) -> int:
        """Ask the batch process holding an interrupted trial to let it run on (B.2 人工恢复)."""
        row, log = await self._live_trial(batch_id, trial_id, decision)
        state = replay_trial_machine(log, trial_id=trial_id).state
        if state is not TrialState.PAUSED_MANUAL or paused_from(log) is not TrialState.RUNNING:
            raise OperationRefused(
                f"{trial_id} is {state}; only a trial interrupted while running resumes into it"
            )
        return await self._ask(row, RESUME_REQUESTED, decision, to=str(TrialState.RUNNING))

    async def _live_trial(
        self, batch_id: str, trial_id: str, decision: ManualDecision
    ) -> tuple[TrialRow, list[EventEnvelope]]:
        if len(decision.reason) < 8:
            raise OperationRefused("a human decision needs a reason of at least 8 characters")
        row, log = await self._load(batch_id, trial_id)
        if self.owner_alive is None or not await self.owner_alive(batch_id):
            raise OperationRefused(
                f"no live batch process holds {batch_id}; only the process that runs a trial "
                "can interrupt or resume it"
            )
        return row, log

    async def _ask(self, row: TrialRow, kind: str, decision: ManualDecision, **extra: str) -> int:
        return await self.events.append(
            EventEnvelope(
                event_id=new_event_id(),
                ts=self.now(),
                batch_id=row.batch_id,
                type=EventType.INCIDENT_OPENED,
                actor=_ACTOR,
                trial_id=row.trial_id,
                payload={
                    "kind": kind,
                    "reviewer": decision.reviewer,
                    "reason": decision.reason,
                    **extra,
                },
            )
        )

    async def resolve(
        self,
        batch_id: str,
        trial_id: str,
        *,
        tier: str,
        penalty: int,
        reviewer: str,
        reason: str,
    ) -> GradeRow:
        if len(reason) < 8:
            raise OperationRefused("a human decision needs a reason of at least 8 characters")
        row, log = await self._load(batch_id, trial_id)
        machine = replay_trial_machine(log, trial_id=trial_id)
        if machine.state not in (TrialState.PAUSED_MANUAL, TrialState.SCORED):
            raise OperationRefused(
                f"{trial_id} is {machine.state}; only a paused or scored trial takes a decision"
            )
        decided_at = self.now()
        grade = self._human_grade(row, log, decided_at, tier=Tier(tier), penalty=penalty)
        existing = await self.grades.list_by_trial(row.batch_id, trial_id)
        grade.human_override = HumanOverride(
            reviewer=reviewer,
            reason=reason,
            at=decided_at,
            previous_tier=Tier(existing[-1].tier) if existing else None,
        )
        paused = machine.state is TrialState.PAUSED_MANUAL
        if paused:
            before = machine.state
            after = machine.apply("resume_verifying", note=reason)
            await self._emit(
                row,
                EventType.INCIDENT_OPENED,
                {
                    "transition": {
                        "event": "resume_verifying",
                        "from": before.value,
                        "to": after.value,
                    },
                    "kind": "manual_resolution",
                    "reviewer": reviewer,
                    "reason": reason,
                },
            )
        stored = await self._append_grade(row, grade, rule_id=str(RuleId.HUMAN_99))
        payload: dict[str, Any] = {
            "rule_id": str(RuleId.HUMAN_99),
            "tier": stored.tier,
            "penalty": penalty,
            "grade": dict(stored.payload),
            "reviewer": reviewer,
            "reason": reason,
        }
        if paused:  # resumed into verifying above; the human grade scores it
            before = machine.state
            after = machine.apply("score", note=reason)
            payload["transition"] = {"event": "score", "from": before.value, "to": after.value}
        await self._emit(row, EventType.GRADE_COMPUTED, payload)
        await self.trials.upsert(
            replace(
                row, state=str(machine.state), validity=str(Validity.VALID), updated_at=decided_at
            )
        )
        if paused:
            await _discard_evidence(log)
        return stored

    async def expire_paused(
        self, batch_id: str, *, max_pause_s: int = MANUAL_PAUSE_LIMIT_S
    ) -> list[str]:
        """Invalidate the batch's trials paused longer than ``max_pause_s``; their ids."""
        now = _instant(self.now())
        expired: list[str] = []
        for row in await self.trials.list_by_batch(batch_id):
            if row.state != str(TrialState.PAUSED_MANUAL):
                continue
            log = await self.events.read(batch_id, trial_id=row.trial_id)
            machine = replay_trial_machine(log, trial_id=row.trial_id)
            paused_at = [
                event.ts
                for event in log
                if (event.payload.get("transition") or {}).get("to")
                == str(TrialState.PAUSED_MANUAL)
            ]
            if machine.state is not TrialState.PAUSED_MANUAL or not paused_at:
                continue
            if paused_from(log) is not TrialState.RUNNING:
                continue  # a pause from verifying waits for a human (B.6), it never expires
            if self.owner_alive is not None and await self.owner_alive(batch_id):
                continue
            waited = (now - _instant(paused_at[-1])).total_seconds()
            if waited < max_pause_s:
                continue
            decision = evaluate_terminal(manual_interrupt_expired=True)
            assert decision is not None
            reason = f"paused {int(waited)} s without a human decision (limit {max_pause_s} s)"
            path = event_path_for_terminal(machine, decision)
            for position, event in enumerate(path):
                before = machine.state
                after = machine.apply(event, note=reason)
                last = position == len(path) - 1
                await self._emit(
                    row,
                    EventType.TRIAL_INVALIDATED if last else EventType.INCIDENT_OPENED,
                    {
                        "transition": {"event": event, "from": before.value, "to": after.value},
                        "kind": "manual_timeout",
                        "code": decision.code,
                        "reason": reason,
                        "retry": False,
                    },
                )
            await self.trials.upsert(
                replace(
                    row,
                    state=str(machine.state),
                    validity=str(Validity.INVALID),
                    updated_at=self.now(),
                )
            )
            expired.append(row.trial_id)
        return expired

    async def close_aborted(self, batch_id: str, *, reason: str) -> list[str]:
        """Invalidate the trials an aborted batch run left unfinished; their ids.

        The run that owned them is dead and nothing retries them (PRD B.1), so each walks
        the legal B.2 path to ``invalid`` as an infrastructure failure whose retries are
        exhausted: ``pending -> invalid``; ``leased``/``running``/``verifying ->
        failed_infra -> invalid``; ``observing``/``awaiting_feedback`` end the observation
        first (``-> verifying``); ``failed_infra -> invalid``. ``paused_manual`` waits for
        a human or the P5 window. Settled trials are skipped, so a second call does nothing.
        """
        decision = evaluate_terminal(isolation_failed=True)
        assert decision is not None
        closed: list[str] = []
        for row in await self.trials.list_by_batch(batch_id):
            if row.state in (str(TrialState.SCORED), str(TrialState.INVALID)):
                continue
            log = await self.events.read(batch_id, trial_id=row.trial_id)
            machine = replay_trial_machine(log, trial_id=row.trial_id)
            if machine.state in (TrialState.SCORED, TrialState.INVALID, TrialState.PAUSED_MANUAL):
                continue
            path = event_path_for_terminal(machine, decision)
            for position, event in enumerate(path):
                before = machine.state
                after = machine.apply(event, note=reason)
                last = position == len(path) - 1
                await self._emit(
                    row,
                    EventType.TRIAL_INVALIDATED if last else EventType.INCIDENT_OPENED,
                    {
                        "transition": {"event": event, "from": before.value, "to": after.value},
                        "kind": "batch_aborted",
                        "code": decision.code,
                        "reason": reason,
                        "retry": False,
                    },
                )
            await self.trials.upsert(
                replace(
                    row,
                    state=str(machine.state),
                    validity=str(Validity.INVALID),
                    updated_at=self.now(),
                )
            )
            closed.append(row.trial_id)
        return closed

    # -- helpers -------------------------------------------------------------------------

    async def _load(self, batch_id: str, trial_id: str) -> tuple[TrialRow, list[EventEnvelope]]:
        row = await self.trials.get(batch_id, trial_id)
        if row is None:
            raise OperationRefused(
                f"no trial {trial_id!r} of batch {batch_id!r} in the result store"
            )
        return row, await self.events.read(row.batch_id, trial_id=trial_id)

    def _human_grade(
        self,
        row: TrialRow,
        log: list[EventEnvelope],
        decided_at: str,
        *,
        tier: Tier,
        penalty: int,
    ) -> Grade:
        """The human grade keeps the recorded summaries and cost; tier and penalty are the human's."""
        decision = Decision.for_rule(
            RuleId.HUMAN_99, f"human decision: tier {tier}, penalty {penalty}"
        )
        inputs = recorded_inputs(log)
        computed = inputs.grade(decided_at=decided_at).grade if inputs is not None else None
        if computed is not None:
            grade = computed
        else:
            grade = Grade(
                trial_id=row.trial_id, tier=tier, decision=decision, decided_at=decided_at
            )
            grade.cost = _recorded_cost(log)
        grade.tier = tier
        grade.penalty = penalty
        grade.decision = decision
        grade.decided_by = DecidedBy.HUMAN
        grade.status = GradeStatus.FINAL
        grade.validity = Validity.VALID
        return grade

    async def _append_grade(self, row: TrialRow, grade: Grade, *, rule_id: str | None) -> GradeRow:
        existing = await self.grades.list_by_trial(row.batch_id, row.trial_id)
        grade.grade_version = max((g.version for g in existing), default=0) + 1
        grade.supersedes = existing[-1].version if existing else None
        stored = GradeRow(
            trial_id=row.trial_id,
            batch_id=row.batch_id,
            version=grade.grade_version,
            tier=str(grade.tier),
            status=str(grade.status),
            decided_by=str(grade.decided_by),
            payload=grade.to_dict(),
            created_at=self.now(),
            rule_id=rule_id,
        )
        await self.grades.insert(stored)
        return stored

    async def _book_resumed_spend(
        self,
        row: TrialRow,
        paused: PausedVerification,
        outcome: TrialOutcome,
        log: list[EventEnvelope],
    ) -> None:
        """Book what the resumed verification spent on judges, like ``BatchDriver._record_cost``.

        The batch run booked the trial's spend up to the pause; this entry is the delta, keyed
        by the resume's ordinal so every resume books once.
        """
        if self.ledger is None or outcome.record is None:
            return
        usage = ((outcome.record.get("extensions") or {}).get("flow") or {}).get("usage") or {}
        spent = float(usage.get("judge_cost_usd") or 0.0) - paused.usage.judge_cost_usd
        resumes = sum(1 for event in log if event.payload.get("kind") == "manual_resume")
        await self.ledger.record(
            CostEntry(
                entry_id=f"{row.batch_id}:{row.trial_id}:tokens:resume-{resumes}",
                batch_id=row.batch_id,
                kind=CostKind.TOKENS,
                source="runner",
                amount_usd=spent,
                quantity=0.0,
                unit="tokens",
                period=self.now()[:7],
            )
        )

    async def _append_recorded_grade(self, row: TrialRow, grade: Mapping[str, Any]) -> None:
        """Store a grade the runner computed, numbered after the trial's existing versions."""
        existing = await self.grades.list_by_trial(row.batch_id, row.trial_id)
        version = max((g.version for g in existing), default=0) + 1
        await self.grades.insert(
            GradeRow(
                trial_id=row.trial_id,
                batch_id=row.batch_id,
                version=version,
                tier=str(grade["tier"]),
                status=str(grade.get("status", "final")),
                decided_by=str(grade.get("decided_by", "auto")),
                payload={**grade, "grade_version": version},
                created_at=self.now(),
                rule_id=(grade.get("decision") or {}).get("rule_id"),
            )
        )

    async def _emit(self, row: TrialRow, event_type: EventType, payload: Mapping[str, Any]) -> None:
        await self.events.append(
            EventEnvelope(
                event_id=new_event_id(),
                ts=self.now(),
                batch_id=row.batch_id,
                type=event_type,
                actor=_ACTOR,
                trial_id=row.trial_id,
                payload=dict(payload),
            )
        )


def recorded_inputs(log: list[EventEnvelope]) -> GradingInputs | None:
    """The grading inputs of the latest grade or manual-review pause that recorded them."""
    for event in reversed(log):
        inputs = event.payload.get("inputs") if event.payload else None
        if isinstance(inputs, Mapping):
            return GradingInputs.from_dict(inputs)
    return None


def paused_from(log: list[EventEnvelope]) -> TrialState | None:
    """The state the trial's latest pause left, if it was ever paused."""
    for event in reversed(log):
        transition = event.payload.get("transition") or {}
        if transition.get("to") == str(TrialState.PAUSED_MANUAL):
            return TrialState(transition["from"])
    return None


def _with_latest_verifier(
    extensions: Mapping[str, Any], log: list[EventEnvelope]
) -> dict[str, Any]:
    """``extensions`` whose ``versions`` list the latest verifier sandbox, as the driver records
    a trial's verifier from its ``sandbox.provisioned`` event."""
    updated = dict(extensions)
    started = [e.payload.get("versions") for e in log if e.type is EventType.TRIAL_STARTED]
    versions = updated.get("versions") or (started[-1] if started else None)
    verifiers = [
        e.payload
        for e in log
        if e.type is EventType.SANDBOX_PROVISIONED and e.payload.get("role") == "verifier"
    ]
    if not isinstance(versions, Mapping) or not verifiers:
        return updated
    guest = verifiers[-1].get("guest")
    record = sandbox_record(
        str(verifiers[-1].get("provider")), guest if isinstance(guest, Mapping) else None
    )
    updated["versions"] = with_sandbox(versions, "verifier", record)
    return updated


async def _discard_evidence(log: list[EventEnvelope]) -> None:
    """Drop the tree a verifying-side pause retained once no human can resume the trial."""
    paused = PausedVerification.from_log(log)
    if paused is not None and paused.evidence is not None:
        await asyncio.to_thread(paused.evidence.discard)


def _recorded_cost(log: list[EventEnvelope]) -> Cost:
    for event in reversed(log):
        cost = event.payload.get("cost") if event.payload else None
        if isinstance(cost, Mapping):
            return Cost(
                agent=float(cost.get("agent", 0.0)),
                judge=float(cost.get("judge", 0.0)),
                user=float(cost.get("user", 0.0)),
            )
    return Cost()
