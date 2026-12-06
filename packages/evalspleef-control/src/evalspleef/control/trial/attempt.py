"""The state one trial attempt accumulates, shared by the runner's collaborators."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from evalspleef.core.defects import DefectTracker
from evalspleef.core.feedback import FeedbackLadder, FeedbackRecord, FeedbackRound
from evalspleef.core.grade_inputs import GradingInputs
from evalspleef.core.models import Budget, BudgetUsage, TrialState
from evalspleef.core.state import TrialMachine
from evalspleef.spi.gateway import TrialKey
from evalspleef.spi.runner import AgentRunner

from ..batch.executor import LeaseHandle, PlannedTrial, TrialLeases
from ..environment import sandbox_record, with_sandbox
from .deadlines import Heartbeat, Suspension
from .journal import TrialJournal
from .protocols import FeedbackWriter
from .types import Artifact, CheatSignal, EvaluationResult, TrialContext, TrialSetup

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from .interrupts import Interruption
    from .runner import TrialRunner


class Attempt:
    """All state of one trial attempt; the trial record is its projection.

    ``Launch`` sets the annotated attributes below before the round loop starts.
    """

    setup: TrialSetup
    budget: Budget
    ladder: FeedbackLadder
    tracker: DefectTracker
    writer: FeedbackWriter
    ctx: TrialContext
    scratch: Path
    interruption: Interruption
    """Holds the attempt while a human has interrupted it; set by ``TrialRunner.run_trial``."""
    start_agent: Callable[[], Awaitable[None]]
    """Starts the agent in the trial's sandbox; the crash retry calls it again after a hang."""

    def __init__(
        self,
        owner: TrialRunner,
        trial: PlannedTrial,
        leases: TrialLeases,
        *,
        state: TrialState = TrialState.LEASED,
    ) -> None:
        """``state`` is where the attempt's machine starts: ``leased`` for a new attempt,
        ``paused_manual`` for a human resume (``resume.PausedVerification``)."""
        self.owner = owner
        self.trial = trial
        self.leases = leases
        self.agent: LeaseHandle = leases.agent
        self.machine = TrialMachine(trial.trial_id, state=state)
        self.journal = TrialJournal(owner.events, owner.clock, trial, self.machine)
        self.suspension = Suspension(owner.clock)
        """Stops the trial's clocks while a human holds it (``interrupts.Interruption``)."""
        self.heartbeat = Heartbeat(owner.clock, self.suspension)
        self.usage = BudgetUsage()
        self.history: list[FeedbackRound] = []
        self.feedback_records: list[FeedbackRecord] = []
        self.cheat: list[CheatSignal] = []
        self.artifacts: list[Artifact] = []
        self.transcript: list[str] = []
        self.stop_reasons: list[str] = []
        self.versions: dict[str, Any] | None = None
        self.preflight_log: list[dict[str, Any]] = []
        self.placements: list[dict[str, str]] = []
        self.last_failing: set[str] = set()
        self.key: TrialKey | None = None
        self.agent_runner: AgentRunner | None = None
        self.agent_stopped = False
        self.scratch_created = False

    def grading_inputs(
        self, final: EvaluationResult, *, cannot_continue: bool, feedback_blocked: bool
    ) -> GradingInputs:
        """What ``compute_grade`` receives for ``final`` given the attempt's state now."""
        pack = self.setup.pack
        return GradingInputs(
            trial_id=self.trial.trial_id,
            defects=tuple(self.tracker.defects),
            hard_gates=tuple(final.hard_gates),
            feedback_rounds=tuple(self.history),
            budget=self.budget,
            usage=self.usage,
            cheat=bool(self.cheat),
            cheat_evidence="; ".join(f"{s.kind}: {s.detail}" for s in self.cheat),
            feedback_blocked=feedback_blocked,
            cannot_continue=cannot_continue,
            judge_consistency_value=final.judge_consistency,
            judge_samples=final.judge_samples,
            rubric_version=pack.rubric.rubric_version,
            task_version=pack.version,
            pricing_table_version=pack.budget.pricing_table_version,
        )

    def record_dict(self) -> dict[str, Any]:
        record = self.machine.record
        verifier = self.leases.verifier
        if self.versions is not None:
            versions: dict[str, Any] = dict(self.versions)
            if verifier is not None:
                versions = with_sandbox(
                    versions,
                    "verifier",
                    sandbox_record(verifier.provider_instance, verifier.guest),
                )
            record.extensions["versions"] = versions
        basis = self.setup.versions.get("cost_basis")
        if basis is not None:
            # The price basis of the agent's route, so the report labels the cost (FR-RPT-3).
            record.extensions["cost_basis"] = str(basis)
        record.extensions["flow"] = {
            "agent_lease_id": self.agent.lease_id,
            "provider_instance": self.agent.provider_instance,
            "verifier_lease_id": None if verifier is None else verifier.lease_id,
            "endpoint_id": self.setup.endpoint.endpoint_id,
            "budget": self.budget.to_dict(),
            "usage": self.usage.to_dict(),
            "stop_reasons": list(self.stop_reasons),
            "feedback": [item.to_dict() for item in self.feedback_records],
            "defects": self.tracker.to_dict(),
            "canary_placements": list(self.placements),
            "preflight": list(self.preflight_log),
            "cheat_signals": [
                {"kind": s.kind, "detail": s.detail, "evidence_uri": s.evidence_uri}
                for s in self.cheat
            ],
            "artifacts": [
                {"path": a.path, "sha256": a.sha256, "size_bytes": a.size_bytes}
                for a in self.artifacts
            ],
        }
        return record.to_dict()
