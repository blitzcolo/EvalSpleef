"""The state one trial attempt accumulates, shared by the runner's collaborators."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from evalspleef.core.defects import DefectTracker
from evalspleef.core.feedback import FeedbackLadder, FeedbackRecord, FeedbackRound
from evalspleef.core.models import Budget, BudgetUsage, TrialState
from evalspleef.core.state import TrialMachine
from evalspleef.spi.gateway import TrialKey
from evalspleef.spi.runner import AgentRunner

from ..batch.executor import LeaseHandle, PlannedTrial, TrialLeases
from ..environment import sandbox_record, with_sandbox
from .deadlines import Heartbeat
from .journal import TrialJournal
from .protocols import FeedbackWriter
from .types import Artifact, CheatSignal, TrialContext, TrialSetup

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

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
    start_agent: Callable[[], Awaitable[None]]
    """Starts the agent in the trial's sandbox; the crash retry calls it again after a hang."""

    def __init__(self, owner: TrialRunner, trial: PlannedTrial, leases: TrialLeases) -> None:
        self.owner = owner
        self.trial = trial
        self.leases = leases
        self.agent: LeaseHandle = leases.agent
        self.machine = TrialMachine(trial.trial_id, state=TrialState.LEASED)
        self.journal = TrialJournal(owner.events, owner.clock, trial, self.machine)
        self.heartbeat = Heartbeat(owner.clock)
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
