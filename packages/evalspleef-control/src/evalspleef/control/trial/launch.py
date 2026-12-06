"""Launching a trial: stage the workspace, prepare the agent sandbox, issue the key, start the agent.

PRD appendix B.2: canary injection, then S3-S5 (upload, identity hygiene, isolation preflight,
moving to another instance when a probe fails), then the trial key and ``trial.started``.
"""

from __future__ import annotations

import asyncio
import functools
import tempfile
from collections.abc import Mapping
from dataclasses import fields
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

from evalspleef.core.defects import DefectCatalog, DefectTracker
from evalspleef.core.events import EventType
from evalspleef.core.feedback import FeedbackLadder
from evalspleef.core.models import Budget, EscalationPolicy
from evalspleef.core.versions import TrialVersions
from evalspleef.spi.runner import AgentRunner, RunnerBudget

from ..batch.executor import LeaseHandle
from ..environment import sandbox_record
from ..taskpack.models import Budget as PackBudget
from ..taskpack.models import TaskPack
from .attempt import Attempt
from .errors import IsolationPreflightFailed
from .journal import iso
from .prepare import (
    StagedWorkspace,
    check_identity_hygiene,
    run_isolation_probes,
    stage_workspace,
    upload_and_verify,
)
from .types import TrialContext, WorkspacePaths

MAX_PREFLIGHT_RETRIES = 2
"""Isolation preflight failures are retried on another instance twice (PRD B.2a, S5)."""
KEY_EXPIRY_BUFFER_S = 900


def core_budget(budget: PackBudget) -> Budget:
    return Budget(
        max_rounds=budget.max_rounds,
        max_feedback_rounds=budget.max_feedback_rounds,
        max_nudges=budget.max_nudges,
        max_total_tokens=budget.max_total_tokens,
        max_wall_clock_s=budget.max_wall_clock_s,
        max_cost_usd=budget.max_cost_usd,
        max_observe_s=budget.max_observe_s,
    )


def workspace_paths(pack: TaskPack) -> WorkspacePaths:
    block = pack.metadata.get("workspace")
    if not isinstance(block, Mapping):
        return WorkspacePaths("/workspace", None, ())
    starter = block.get("starter")
    entries = block.get("entry_files") or ()
    return WorkspacePaths(
        remote_root=str(block.get("mount") or "/workspace"),
        starter_dir=pack.file(starter) if isinstance(starter, str) and starter else None,
        entry_files=tuple(str(entry) for entry in entries),
    )


class Launch:
    """Brings an attempt from the leased sandbox to a started agent."""

    def __init__(self, attempt: Attempt) -> None:
        self.attempt = attempt

    async def start(self) -> str:
        """Prepare the trial, start the agent and return the instruction it was started with."""
        attempt = self.attempt
        owner, trial = attempt.owner, attempt.trial
        attempt.setup = owner.resolve(trial)
        pack = attempt.setup.pack
        attempt.budget = core_budget(pack.budget)
        attempt.ladder = FeedbackLadder(
            EscalationPolicy(
                f1_no_progress_rounds=pack.budget.escalation.f1_no_progress_rounds,
                f2_no_progress_rounds=pack.budget.escalation.f2_no_progress_rounds,
            )
        )
        # The pack's defect catalogue lists only feedbackable items; grading tracks every item.
        attempt.tracker = DefectTracker(DefectCatalog.from_rubric_set(pack.rubric))
        attempt.writer = owner.writer_factory(pack)
        workspace = workspace_paths(pack)
        attempt.scratch = Path(tempfile.mkdtemp(prefix="evalspleef-trial-", dir=owner.scratch_root))
        attempt.scratch_created = True

        token = owner.canary.register(trial.trial_id)
        attempt.machine.record.canary_token = token
        staged = await asyncio.to_thread(
            stage_workspace,
            pack=pack,
            workspace=workspace,
            trial_id=trial.trial_id,
            token=token,
            scratch=attempt.scratch,
        )
        attempt.placements = [
            {"path": p.path, "kind": p.kind, "sha256": staged.hashes[p.path]}
            for p in staged.placements
        ]
        await attempt.journal.emit(EventType.CANARY_INJECTED, {"placements": attempt.placements})

        attempt.agent = await self._prepare_agent(staged, workspace)
        attempt.ctx = TrialContext(
            trial=trial,
            pack=pack,
            endpoint=attempt.setup.endpoint,
            budget=attempt.budget,
            escalation=attempt.ladder.escalation,
            workspace=workspace,
            agent=attempt.agent,
            leases=attempt.leases,
            canary_token=token,
            instruction=staged.instruction,
            scratch_dir=attempt.scratch,
        )

        budget = attempt.budget
        attempt.key = await owner.gateway.issue_key(
            trial_id=trial.trial_id,
            endpoint_id=attempt.setup.endpoint.endpoint_id,
            max_budget_usd=budget.max_cost_usd,
            max_tokens=budget.max_total_tokens,
            expires_at=iso(owner.clock.now() + budget.max_wall_clock_s + KEY_EXPIRY_BUFFER_S),
        )
        agent_runner = attempt.agent_runner = owner.runner_factory(trial)
        attempt.heartbeat.enabled = agent_runner.watch_heartbeat(attempt.heartbeat.beat)
        provider_environment = await owner.environments.get(attempt.agent.provider_instance)
        attempt.versions = self._trial_versions(agent_runner, provider_environment).to_dict()
        await attempt.journal.advance(
            "start",
            EventType.TRIAL_STARTED,
            {
                "lease_id": attempt.agent.lease_id,
                "provider_instance": attempt.agent.provider_instance,
                "endpoint_id": attempt.setup.endpoint.endpoint_id,
                "key_id": attempt.key.key_id,
                "key_expires_at": attempt.key.expires_at,
                "versions": attempt.versions,
            },
        )
        attempt.start_agent = functools.partial(
            agent_runner.start,
            attempt.agent.sandbox,
            gateway_url=attempt.setup.endpoint.gateway_url,
            trial_key=attempt.key.secret,
            model_alias=attempt.setup.endpoint.model_alias,
            instruction=staged.instruction,
            budget=RunnerBudget(
                max_total_tokens=budget.max_total_tokens,
                max_cost_usd=budget.max_cost_usd,
                max_wall_clock_s=budget.max_wall_clock_s,
            ),
        )
        await attempt.start_agent()
        return staged.instruction

    async def _prepare_agent(
        self, staged: StagedWorkspace, workspace: WorkspacePaths
    ) -> LeaseHandle:
        """S3-S5 on the leased sandbox; a failed preflight moves on to another instance."""
        attempt = self.attempt
        owner = attempt.owner
        agent = attempt.leases.agent
        tried = {agent.provider_instance}
        retry = 0
        while True:
            try:
                await self._prepare_once(agent, staged, workspace, retry)
                return agent
            except IsolationPreflightFailed:
                if retry >= MAX_PREFLIGHT_RETRIES or owner.replacer is None:
                    raise
                await agent.sandbox.destroy()
                agent = await owner.replacer.replace(attempt.trial, agent, exclude=frozenset(tried))
                attempt.agent = agent  # teardown must see the replacement even if it fails too
                tried.add(agent.provider_instance)
                retry += 1

    async def _prepare_once(
        self, agent: LeaseHandle, staged: StagedWorkspace, workspace: WorkspacePaths, retry: int
    ) -> None:
        attempt = self.attempt
        trial = attempt.trial
        await upload_and_verify(agent.sandbox, staged, workspace.remote_root, attempt.scratch)
        await check_identity_hygiene(
            agent.sandbox,
            identifiers=[
                trial.trial_id,
                trial.task_id,
                trial.model,
                trial.batch_id,
                "evalspleef",
                "harbor",
            ],
            workspace_root=workspace.remote_root,
        )
        profile = attempt.owner.providers.sandbox_instance(
            agent.provider_instance
        ).isolation_profile()
        results = await run_isolation_probes(agent.sandbox, profile)
        failed = [result for result in results if not result.passed]
        payload = {
            "attempt": retry,
            "lease_id": agent.lease_id,
            "provider_instance": agent.provider_instance,
            "passed": not failed,
            "probes": [result.to_dict() for result in results],
            "waived": sorted(profile.waivers()),
        }
        attempt.preflight_log.append(payload)
        await attempt.journal.emit(EventType.PREFLIGHT_RESULT, payload)
        if failed:
            raise IsolationPreflightFailed(
                f"isolation probes failed on {agent.provider_instance}: "
                + ", ".join(result.invariant for result in failed),
                detail={"invariants": [result.invariant for result in failed]},
            )

    def _trial_versions(
        self, shell: AgentRunner, provider_environment: Mapping[str, Any]
    ) -> TrialVersions:
        """What this trial runs against (PRD FR-MOD-09), recorded when the agent starts.

        ``execution_environment`` pairs the provider's report (host, runtime, guest as the
        runtime sees it) with the guest the agent sandbox itself reported at lease time.
        """
        attempt = self.attempt
        setup, trial, agent = attempt.setup, attempt.trial, attempt.agent
        known = {f.name for f in fields(TrialVersions)}
        seed = {key: value for key, value in setup.versions.items() if key in known}
        pack = setup.pack
        modes = shell.supported_modes
        template = trial.template
        values: dict[str, Any] = {
            "model_version": trial.model,
            "freeze_hash": "unfrozen",
            **seed,
            "task_version": pack.version,
            "shell_version": f"{shell.name}@{shell.version}",
            "image_digest": template.digest,
            "rubric_version": pack.rubric.rubric_version,
            "grader_version": f"evalspleef-core@{package_version('evalspleef-core')}",
            "endpoint_id": setup.endpoint.endpoint_id,
            "sandbox_adapter": attempt.owner.providers.sandbox_instance(
                agent.provider_instance
            ).name,
            "provider_instance": agent.provider_instance,
            "template_digest": template.digest,
            "runner_mode": next(iter(modes)) if len(modes) == 1 else None,
            "execution_environment": {
                "provider": dict(provider_environment),
                "sandboxes": {"agent": sandbox_record(agent.provider_instance, agent.guest)},
            },
        }
        return TrialVersions(**values)
