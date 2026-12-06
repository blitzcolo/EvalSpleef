"""``spleef trials``: list, regrade, void, expire-paused, resolve and resume single trials."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import typer

from evalspleef.control.batch.executor import (
    LeaseHandle,
    PlannedTrial,
    TrialLeases,
    TrialOutcome,
)
from evalspleef.control.batch.operations import OperationRefused, TrialOperations
from evalspleef.control.leases.manager import LeaseRequest
from evalspleef.control.ledger import CostLedger
from evalspleef.control.observe import Evaluator
from evalspleef.control.probes.clock import SystemClock
from evalspleef.control.scheduling.matching import verifier_requirements
from evalspleef.control.service.batch_owner import BatchOwnerLeases
from evalspleef.control.store.rows import TrialRow
from evalspleef.control.taskpack import load_task_pack
from evalspleef.control.trial import ModelEndpoint, TrialRunner, TrialSetup
from evalspleef.control.trial.interrupts import PAUSE_REFUSED
from evalspleef.control.trial.resume import ManualDecision, PausedVerification
from evalspleef.control.trial.retained import RetainedEvidence
from evalspleef.core.canary import CanaryRegistry
from evalspleef.core.events import EventEnvelope
from evalspleef.core.models import TrialState
from evalspleef.spi.runner import AgentRunner

from ._shared import (
    BATCH_OPT,
    EVENTS_OPT,
    MODELS_OPT,
    PROVIDERS_OPT,
    STATE_OPT,
    STORE_OPT,
    TASKS_OPT,
    TEMPLATES_OPT,
    cli_settings,
    run_coro,
    store_settings,
)
from .context import (
    AppContext,
    Settings,
)
from .errors import EXIT_SUCCESS, DomainError, UsageError

__all__ = ["trials_app"]

WAIT_OPT = typer.Option(
    60.0, "--wait-s", min=1.0, help="how long to wait for the batch process to act"
)

trials_app = typer.Typer(no_args_is_help=True)


def _operations(ctx: AppContext) -> TrialOperations:
    clock = SystemClock()
    owners = BatchOwnerLeases(ctx.db, holder=f"cli:{os.getpid()}", clock=clock)

    async def owner_alive(batch_id: str) -> bool:
        owner = await owners.get(batch_id)
        return owner is not None and owner.expires_at > clock.now()

    return TrialOperations(
        events=ctx.events,
        trials=ctx.trials,
        grades=ctx.grades,
        now=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ledger=CostLedger(ctx.db),
        owner_alive=owner_alive,
    )


async def _await_reply(ctx: AppContext, request: Request, after_seq: int) -> EventEnvelope:
    """The batch process's answer to ``request`` appended at ``after_seq``, waited for at most
    ``request.wait_s`` seconds."""

    async def scan() -> EventEnvelope:
        cursor = after_seq
        while True:
            async for event in ctx.events.subscribe(request.batch_id, after_seq=cursor, wait_s=1.0):
                cursor += 1
                if event.trial_id != request.trial_id:
                    continue
                if (event.payload.get("transition") or {}).get("event") == request.transition:
                    return event
                if request.refusal is not None and event.payload.get("kind") == request.refusal:
                    raise DomainError(f"the batch process refused: {event.payload.get('message')}")

    try:
        return await asyncio.wait_for(scan(), timeout=request.wait_s)
    except TimeoutError:
        raise DomainError(
            f"no reply from the batch process within {request.wait_s} s; the trial may have "
            f"ended (see `spleef trials list --batch-id {request.batch_id}`)"
        ) from None


@dataclass(frozen=True)
class Request:
    """A move only the batch process running the trial makes, and what answers the request:
    the ``transition`` it records, or its ``refusal``."""

    batch_id: str
    trial_id: str
    transition: str
    refusal: str | None
    wait_s: float


Ask = Callable[[TrialOperations], Awaitable[int]]
"""Appends the request through the operations; returns its position in the event stream."""


async def _trial_operation(
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    action: Callable[[TrialOperations], Awaitable[str]],
) -> int:
    async with AppContext(store_settings(store_url, events_url, state_dir)) as ctx:
        try:
            typer.echo(await action(_operations(ctx)))
        except OperationRefused as exc:
            raise DomainError(str(exc)) from exc
        return EXIT_SUCCESS


@trials_app.command("list")
def trials_list(
    batch_id: str = typer.Option(..., "--batch-id"),
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """List the trials of a batch with state, validity and the latest grade."""

    async def run() -> int:
        async with AppContext(store_settings(store_url, events_url, state_dir)) as ctx:
            for row in await ctx.trials.list_by_batch(batch_id):
                grades = await ctx.grades.list_by_trial(row.batch_id, row.trial_id)
                latest = (
                    f"v{grades[-1].version} {grades[-1].tier} ({grades[-1].decided_by})"
                    if grades
                    else "-"
                )
                typer.echo(f"{row.trial_id}\t{row.state}\t{row.validity}\t{latest}")
            return EXIT_SUCCESS

    run_coro(run())


@trials_app.command("regrade")
def trials_regrade(
    batch_id: str = typer.Option(..., "--batch-id"),
    trial_id: str = typer.Option(..., "--trial-id"),
    reason: str = typer.Option(..., "--reason"),
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Re-run grading on the recorded inputs and append a grade version (appendix B.6)."""

    async def action(ops: TrialOperations) -> str:
        row = await ops.regrade(batch_id, trial_id, reason=reason)
        return f"{trial_id}  grade v{row.version}: {row.tier} ({row.rule_id})"

    run_coro(_trial_operation(store_url, events_url, state_dir, action))


@trials_app.command("void")
def trials_void(
    batch_id: str = typer.Option(..., "--batch-id"),
    trial_id: str = typer.Option(..., "--trial-id"),
    reason: str = typer.Option(..., "--reason"),
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Invalidate a trial along the legal path; it leaves the leaderboard (appendix B.6)."""

    async def action(ops: TrialOperations) -> str:
        state = await ops.void(batch_id, trial_id, reason=reason)
        return f"{trial_id}  -> {state}"

    run_coro(_trial_operation(store_url, events_url, state_dir, action))


@trials_app.command("expire-paused")
def trials_expire_paused(
    batch_id: str = typer.Option(..., "--batch-id"),
    max_pause_s: int = typer.Option(1800, "--max-pause-s", min=1),
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Invalidate trials paused for a human longer than the window (P5, 30 min by default)."""

    async def action(ops: TrialOperations) -> str:
        expired = await ops.expire_paused(batch_id, max_pause_s=max_pause_s)
        return "\n".join(f"{trial_id}  -> invalid (P5)" for trial_id in expired) or "none expired"

    run_coro(_trial_operation(store_url, events_url, state_dir, action))


@trials_app.command("resolve")
def trials_resolve(
    batch_id: str = typer.Option(..., "--batch-id"),
    trial_id: str = typer.Option(..., "--trial-id"),
    tier: str = typer.Option(..., "--tier", help="P, A, B+, B, C+, C, D or F"),
    penalty: int = typer.Option(..., "--penalty"),
    reviewer: str = typer.Option(..., "--reviewer"),
    reason: str = typer.Option(..., "--reason"),
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Record a human decision for a paused trial, or override a scored one (appendix B.7)."""

    async def action(ops: TrialOperations) -> str:
        row = await ops.resolve(
            batch_id, trial_id, tier=tier, penalty=penalty, reviewer=reviewer, reason=reason
        )
        return f"{trial_id}  grade v{row.version}: {row.tier} (human, {reviewer})"

    run_coro(_trial_operation(store_url, events_url, state_dir, action))


@trials_app.command("resume")
def trials_resume(
    batch_id: str = typer.Option(..., "--batch-id"),
    trial_id: str = typer.Option(..., "--trial-id"),
    to: str = typer.Option("verifying", "--to", help="state to resume into"),
    reviewer: str = typer.Option(..., "--reviewer"),
    reason: str = typer.Option(..., "--reason"),
    wait_s: float = WAIT_OPT,
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    batch: Path = BATCH_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Resume a paused trial (appendix B.2, 人工恢复) where it was paused.

    --to verifying: a trial paused in verification is verified again on its retained evidence
    in a fresh verifier sandbox, with the judge panel of --batch. --to running: the live batch
    process continues an interrupted trial on the same sandbox and endpoint.
    """
    decision = ManualDecision(reviewer, reason)
    if to == str(TrialState.RUNNING):
        request = Request(batch_id, trial_id, "resume_running", None, wait_s)
        run_coro(
            _request(
                store_settings(store_url, events_url, state_dir),
                request,
                lambda ops: ops.request_resume_running(batch_id, trial_id, decision),
            )
        )
        return
    if to != str(TrialState.VERIFYING):
        raise typer.BadParameter(
            "--to takes verifying (a pause in verification) or running (an interrupt); a trial "
            "resumes where it was paused",
            param_hint="--to",
        )
    settings = cli_settings(
        models, providers, batch, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    run_coro(_resume(settings, batch_id, trial_id, reviewer=reviewer, reason=reason))


@trials_app.command("pause")
def trials_pause(
    batch_id: str = typer.Option(..., "--batch-id"),
    trial_id: str = typer.Option(..., "--trial-id"),
    reviewer: str = typer.Option(..., "--reviewer"),
    reason: str = typer.Option(..., "--reason"),
    wait_s: float = WAIT_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Interrupt a running trial (appendix B.2, 人工中断); its sandbox waits up to 30 min.

    The live batch process that runs the trial makes the move at the agent's next step and
    keeps its sandbox and session; `trials resume --to running` continues it.
    """
    request = Request(batch_id, trial_id, "pause", PAUSE_REFUSED, wait_s)
    decision = ManualDecision(reviewer, reason)
    run_coro(
        _request(
            store_settings(store_url, events_url, state_dir),
            request,
            lambda ops: ops.request_pause(batch_id, trial_id, decision),
        )
    )


async def _request(settings: Settings, request: Request, ask: Ask) -> int:
    async with AppContext(settings) as ctx:
        try:
            asked = await ask(_operations(ctx))
        except OperationRefused as exc:
            raise DomainError(str(exc)) from exc
        event = await _await_reply(ctx, request, asked)
        moved = event.payload["transition"]["to"]
        until = event.payload.get("resume_by")
        typer.echo(f"{request.trial_id}  -> {moved}" + (f" (resume by {until})" if until else ""))
        return EXIT_SUCCESS


def _no_agent(trial: PlannedTrial) -> AgentRunner:
    raise UsageError(f"the resumed verification of {trial.trial_id} starts no agent")


async def _resume(
    settings: Settings, batch_id: str, trial_id: str, *, reviewer: str, reason: str
) -> int:
    async with AppContext(settings) as ctx:
        batch_config = ctx.load_batch_config()
        if batch_config.batch != batch_id:
            raise UsageError(
                f"--batch configures {batch_config.batch!r}, not the trial's batch {batch_id!r}"
            )
        gateway_url = ctx.gateway_data_url()
        judges = await ctx.build_judges(batch_config, gateway_url)
        family = (await ctx.model_registry.resolve(batch_config.models[0])).family
        decision = ManualDecision(reviewer, reason, tuple(sorted(judges)))

        async def reverify(
            row: TrialRow, paused: PausedVerification, evidence: RetainedEvidence
        ) -> TrialOutcome:
            pack = load_task_pack(ctx.settings.tasks_dir / row.task_id)
            trial = paused.planned_trial(row.batch_id, row.trial_id, pack.requirements)
            endpoint = ModelEndpoint(paused.endpoint_id, paused.model_alias, gateway_url)

            runner = TrialRunner(
                events=ctx.events,
                gateway=ctx.gateway_admin(),
                providers=ctx.providers,
                resolve=lambda _: TrialSetup(pack=pack, endpoint=endpoint),
                runner_factory=_no_agent,
                evaluator=Evaluator.for_regrade(
                    evidence.tree,
                    judges=judges,
                    target_family=family,
                    allow_single_judge=batch_config.allow_single_judge_vendor,
                    judge_max_parallel_per_vendor=batch_config.judge_max_parallel_per_vendor,
                    verify_root=ctx.verify_root(),
                ),
                canary=CanaryRegistry.from_dict(paused.canary_tokens),
                clock=SystemClock(),
                environments=ctx.environments(),
            )
            routes = trial.verifier_routes
            instance = paused.verifier_instance if paused.verifier_instance in routes else routes[0]
            leases = ctx.lease_manager()
            async with AsyncExitStack() as stack:

                async def open_verifier() -> LeaseHandle:
                    request = LeaseRequest(
                        batch_id=trial.batch_id,
                        trial_id=trial.trial_id,
                        role="verifier",
                        instance=instance,
                        requirements=verifier_requirements(trial.requirements),
                        template=trial.template,
                    )
                    leased = await stack.enter_async_context(leases.lease(request))
                    return LeaseHandle(
                        leased.lease_id,
                        leased.role,
                        leased.instance,
                        leased.host_id,
                        leased.sandbox,
                        guest=leased.guest,
                    )

                return await runner.resume_verifying(
                    trial, TrialLeases(paused.agent_handle(), open_verifier), paused, decision
                )

        try:
            row = await _operations(ctx).resume_verifying(batch_id, trial_id, decision, reverify)
        except OperationRefused as exc:
            raise DomainError(str(exc)) from exc
        grades = await ctx.grades.list_by_trial(batch_id, trial_id)
        latest = f"  grade v{grades[-1].version}: {grades[-1].tier}" if grades else ""
        typer.echo(f"{trial_id}  -> {row.state}{latest}")
        return EXIT_SUCCESS
