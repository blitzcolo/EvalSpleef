"""``spleef trials``: list, regrade, void, expire-paused and resolve single trials."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import typer

from evalspleef.control.batch.operations import OperationRefused, TrialOperations

from ._shared import (
    EVENTS_OPT,
    STATE_OPT,
    STORE_OPT,
    run_coro,
    store_settings,
)
from .context import (
    AppContext,
)
from .errors import EXIT_SUCCESS, DomainError

__all__ = ["trials_app"]

trials_app = typer.Typer(no_args_is_help=True)


async def _trial_operation(
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    action: Callable[[TrialOperations], Awaitable[str]],
) -> int:
    async with AppContext(store_settings(store_url, events_url, state_dir)) as ctx:
        operations = TrialOperations(
            events=ctx.events,
            trials=ctx.trials,
            grades=ctx.grades,
            now=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        try:
            typer.echo(await action(operations))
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
