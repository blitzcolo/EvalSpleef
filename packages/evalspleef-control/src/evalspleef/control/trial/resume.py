"""What a verifying-side pause keeps so a human can resume the trial (PRD appendix B.2, B.6).

B.2 row ``paused_manual -> verifying``: trigger 人工恢复, guard 人工给出决定, side effect 记录人工操作.
When the final verification cannot conclude (judge unavailable, inconclusive items, low judge
agreement, no grade), the runner records a :class:`PausedVerification` under ``resume`` in the
pause event's payload and copies the sanitised candidate tree it verified to the retain root.
Both sandboxes are destroyed as usual (AGENTS rule 4). A human resume, from any process that
reads the same event store, verifies that tree again in a fresh verifier sandbox from the
trial's immutable template (``TrialRunner.resume_verifying``), folds the new verdicts into the
defect state as it stood at the pause and grades.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from evalspleef.core.defects import DefectCatalog, DefectTracker
from evalspleef.core.events import EventEnvelope
from evalspleef.core.grade_inputs import GradingInputs
from evalspleef.core.models import Budget, BudgetUsage, EscalationPolicy, TrialState
from evalspleef.spi.caps import RuntimeRequirements
from evalspleef.spi.errors import SandboxLost
from evalspleef.spi.sandbox import ExecResult, Sandbox, TemplateRef

from ..batch.executor import LeaseHandle, PlannedTrial
from .launch import workspace_paths
from .retained import RetainedEvidence
from .types import CheatSignal, EvaluationResult, TrialContext

if TYPE_CHECKING:
    from .attempt import Attempt

__all__ = [
    "OPERATOR",
    "RESUME_KEY",
    "ManualDecision",
    "PausedVerification",
]

RESUME_KEY = "resume"
"""Payload key of the pause event that carries the :class:`PausedVerification`."""
OPERATOR = "operator"
"""Actor of the event that records the human resume."""


@dataclass(frozen=True)
class ManualDecision:
    """Who resumed the trial and why; ``judges`` is the panel the new verification uses."""

    reviewer: str
    reason: str
    judges: tuple[str, ...] = ()


@dataclass(frozen=True)
class PausedVerification:
    """The attempt state a resumed verification continues from, as recorded at the pause.

    ``inputs`` are the grading inputs before the final verdicts were folded into the defects,
    so a resume folds its own verdicts into the same starting point.
    """

    trial_fields: Mapping[str, Any]
    """The planned trial without its requirements, which come from the task pack."""
    agent_lease_id: str
    agent_instance: str
    verifier_instance: str | None
    endpoint_id: str
    model_alias: str
    inputs: GradingInputs
    budget: Budget
    usage: BudgetUsage
    regressed: tuple[str, ...]
    rounds_observed: int
    last_failing: tuple[str, ...]
    cheat: tuple[CheatSignal, ...]
    canary_tokens: Mapping[str, str]
    """Every token the batch process had registered at the pause, for the canary scan (I13)."""
    versions: Mapping[str, Any] | None
    evidence: RetainedEvidence | None = None

    @classmethod
    def capture(
        cls,
        attempt: Attempt,
        final: EvaluationResult,
        *,
        cannot_continue: bool,
        feedback_blocked: bool,
    ) -> PausedVerification:
        """Snapshot ``attempt`` now; the payload round trip copies every mutable record."""
        trial = attempt.trial
        verifier = attempt.leases.verifier
        inputs = attempt.grading_inputs(
            final, cannot_continue=cannot_continue, feedback_blocked=feedback_blocked
        )
        payload = {
            "trial": {
                "cell_id": trial.cell_id,
                "task_id": trial.task_id,
                "model": trial.model,
                "shell": trial.shell,
                "epoch": trial.epoch,
                "index": trial.index,
                "attempt": trial.attempt,
                "endpoint_id": trial.endpoint_id,
                "template": {
                    "kind": trial.template.kind,
                    "ref": trial.template.ref,
                    "digest": trial.template.digest,
                },
                "agent_routes": list(trial.agent_routes),
                "verifier_routes": list(trial.verifier_routes),
            },
            "agent": {
                "lease_id": attempt.agent.lease_id,
                "provider_instance": attempt.agent.provider_instance,
            },
            "verifier_instance": None if verifier is None else verifier.provider_instance,
            "endpoint": {
                "endpoint_id": attempt.setup.endpoint.endpoint_id,
                "model_alias": attempt.setup.endpoint.model_alias,
            },
            "inputs": inputs.to_dict(),
            "defects": {
                "regressed": [d.defect_id for d in attempt.tracker.regressed_defects()],
                "last_round": attempt.tracker.last_round,
            },
            "last_failing": sorted(attempt.last_failing),
            "cheat": [
                {"kind": s.kind, "detail": s.detail, "evidence_uri": s.evidence_uri}
                for s in attempt.cheat
            ],
            "canary_tokens": attempt.owner.canary.to_dict(),
            "versions": attempt.versions,
            "evidence": None,
        }
        return cls.from_payload(payload)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> PausedVerification:
        inputs = GradingInputs.from_dict(payload["inputs"])
        if inputs.budget is None or inputs.usage is None:
            raise ValueError("a paused verification records the budget and its usage")
        evidence = payload.get("evidence")
        return cls(
            trial_fields=dict(payload["trial"]),
            agent_lease_id=str(payload["agent"]["lease_id"]),
            agent_instance=str(payload["agent"]["provider_instance"]),
            verifier_instance=payload.get("verifier_instance"),
            endpoint_id=str(payload["endpoint"]["endpoint_id"]),
            model_alias=str(payload["endpoint"]["model_alias"]),
            inputs=inputs,
            budget=inputs.budget,
            usage=inputs.usage,
            regressed=tuple(payload["defects"]["regressed"]),
            rounds_observed=int(payload["defects"]["last_round"]),
            last_failing=tuple(payload["last_failing"]),
            cheat=tuple(
                CheatSignal(str(s["kind"]), str(s.get("detail") or ""), s.get("evidence_uri"))
                for s in payload["cheat"]
            ),
            canary_tokens={str(k): str(v) for k, v in payload["canary_tokens"].items()},
            versions=payload.get("versions"),
            evidence=None
            if evidence is None
            else RetainedEvidence(Path(evidence["tree"]), dict(evidence["files"])),
        )

    @classmethod
    def from_log(cls, log: Sequence[EventEnvelope]) -> PausedVerification | None:
        """The snapshot recorded by the trial's latest pause, if that pause recorded one."""
        for event in reversed(log):
            transition = event.payload.get("transition") or {}
            if transition.get("to") == str(TrialState.PAUSED_MANUAL):
                snapshot = event.payload.get(RESUME_KEY)
                return None if snapshot is None else cls.from_payload(snapshot)
        return None

    def to_payload(self) -> dict[str, Any]:
        return {
            "trial": dict(self.trial_fields),
            "agent": {"lease_id": self.agent_lease_id, "provider_instance": self.agent_instance},
            "verifier_instance": self.verifier_instance,
            "endpoint": {"endpoint_id": self.endpoint_id, "model_alias": self.model_alias},
            "inputs": self.inputs.to_dict(),
            "defects": {"regressed": list(self.regressed), "last_round": self.rounds_observed},
            "last_failing": list(self.last_failing),
            "cheat": [
                {"kind": s.kind, "detail": s.detail, "evidence_uri": s.evidence_uri}
                for s in self.cheat
            ],
            "canary_tokens": dict(self.canary_tokens),
            "versions": None if self.versions is None else dict(self.versions),
            "evidence": None
            if self.evidence is None
            else {"tree": str(self.evidence.tree), "files": dict(self.evidence.files)},
        }

    def with_evidence(self, evidence: RetainedEvidence | None) -> PausedVerification:
        return replace(self, evidence=evidence)

    def planned_trial(
        self, batch_id: str, trial_id: str, requirements: RuntimeRequirements
    ) -> PlannedTrial:
        fields = self.trial_fields
        template = fields["template"]
        return PlannedTrial(
            trial_id=trial_id,
            batch_id=batch_id,
            cell_id=str(fields["cell_id"]),
            task_id=str(fields["task_id"]),
            model=str(fields["model"]),
            shell=str(fields["shell"]),
            epoch=int(fields["epoch"]),
            index=int(fields["index"]),
            requirements=requirements,
            template=TemplateRef(template["kind"], str(template["ref"]), str(template["digest"])),
            agent_routes=tuple(fields["agent_routes"]),
            verifier_routes=tuple(fields["verifier_routes"]),
            endpoint_id=fields.get("endpoint_id"),
            attempt=int(fields.get("attempt") or 0),
        )

    def agent_handle(self) -> LeaseHandle:
        """The trial's agent lease; its sandbox was destroyed when the trial paused."""
        return LeaseHandle(
            self.agent_lease_id,
            "agent",
            self.agent_instance,
            None,
            DestroyedSandbox(self.agent_lease_id),
        )

    def restore(self, attempt: Attempt, scratch: Path) -> None:
        """Give a resumed ``attempt`` (setup already resolved) the state recorded at the pause."""
        pack = attempt.setup.pack
        token = self.canary_tokens[attempt.trial.trial_id]
        attempt.budget = self.budget
        attempt.tracker = DefectTracker.restore(
            DefectCatalog.from_rubric_set(pack.rubric),
            self.inputs.defects,
            regressed=self.regressed,
            last_round=self.rounds_observed,
        )
        attempt.history = list(self.inputs.feedback_rounds)
        attempt.usage = replace(self.usage)
        attempt.cheat = list(self.cheat)
        attempt.last_failing = set(self.last_failing)
        attempt.versions = None if self.versions is None else dict(self.versions)
        attempt.machine.record.canary_token = token
        attempt.scratch = scratch
        attempt.scratch_created = True
        attempt.ctx = TrialContext(
            trial=attempt.trial,
            pack=pack,
            endpoint=attempt.setup.endpoint,
            budget=self.budget,
            escalation=EscalationPolicy(
                f1_no_progress_rounds=pack.budget.escalation.f1_no_progress_rounds,
                f2_no_progress_rounds=pack.budget.escalation.f2_no_progress_rounds,
            ),
            workspace=workspace_paths(pack),
            agent=attempt.agent,
            leases=attempt.leases,
            canary_token=token,
            instruction="",
            scratch_dir=scratch,
        )


class DestroyedSandbox(Sandbox):
    """The agent sandbox of a paused trial, destroyed at the pause (AGENTS rule 4).

    A resumed verification reads the retained tree instead; any call here is a bug.
    """

    def __init__(self, lease_id: str) -> None:
        self.id = f"destroyed:{lease_id}"

    def _lost(self) -> SandboxLost:
        return SandboxLost(f"the agent sandbox of lease {self.id} was destroyed at the pause")

    async def exec(self, cmd: str | list[str], **_: Any) -> ExecResult:
        raise self._lost()

    async def upload(self, local: Path, remote: str, *, read_only: bool = False) -> None:
        raise self._lost()

    async def download(self, remote: str, local: Path, *, max_bytes: int | None = None) -> None:
        raise self._lost()

    async def destroy(self) -> None:
        raise self._lost()
