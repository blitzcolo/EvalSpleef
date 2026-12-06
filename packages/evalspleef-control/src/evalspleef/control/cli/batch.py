"""``spleef batch``: plan, freeze, run, costs and report.

The regrade-agreement and stability checks come from :mod:`.batch_checks` and are registered
first, so they keep their place at the top of ``spleef batch --help``.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import typer

from evalspleef.control.batch import (
    BatchDriver,
    BatchRunResult,
    JudgeGuardFacts,
    build_freeze_record,
    freeze_guards,
)
from evalspleef.control.batch.lifecycle import batch_transition_event
from evalspleef.control.batch.mirrors import verify_mirrors
from evalspleef.control.batch.release import ReleaseInputs, build_release
from evalspleef.control.endpoints import EngineLogStore, make_endpoint_id
from evalspleef.control.events import verify_projection
from evalspleef.control.ledger import CostLedger
from evalspleef.control.probes import SystemClock
from evalspleef.control.providers import ProviderNotFoundError
from evalspleef.control.service import BatchOwner
from evalspleef.control.store.rows import GradeRow
from evalspleef.control.taskpack import lint_task_pack_dir
from evalspleef.core.batch import BatchMachine, BatchState
from evalspleef.core.models import CellStatus
from evalspleef.core.report import BatchReport, TrialResult, cell_id_for
from evalspleef.spi.errors import SpleefError
from evalspleef.spi.model import (
    ModelEndpointProvider,
    TeardownMode,
)

from ._shared import (
    BATCH_OPT,
    EVENTS_OPT,
    JSON_OPT,
    MODELS_OPT,
    PROVIDERS_OPT,
    STATE_OPT,
    STORE_OPT,
    TASKS_OPT,
    TEMPLATES_OPT,
    check_account_urls,
    cli_settings,
    emit_json,
    run_coro,
    store_settings,
)
from .batch_checks import register_batch_checks
from .context import (
    AppContext,
    StoredEndpointStates,
)
from .errors import EXIT_DOMAIN, EXIT_SUCCESS, CliError, DomainError, UsageError
from .hosts_gateway import serve_hostd_gateway

__all__ = ["batch_app"]

batch_app = typer.Typer(no_args_is_help=True)
register_batch_checks(batch_app)


def _plan_row(cell: Any) -> tuple[str, str, str, str, str]:
    status = cell.skip_reason or "ok"
    return (
        cell.cell_id,
        cell.task.task_id,
        f"{cell.model.slug}@{cell.model.spec_version}",
        cell.model.shell,
        f"{status} ({len(cell.trials)} trial(s))",
    )


@batch_app.command("plan")
def batch_plan(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    batch: Path = BATCH_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """Plan the batch: cells, skips with reasons, and the worst-case budget."""
    run_coro(
        _batch_plan(
            models,
            providers,
            batch,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            as_json,
        )
    )


async def _batch_plan(
    models: Path,
    providers: Path,
    batch: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    as_json: bool,
) -> int:
    settings = cli_settings(
        models, providers, batch, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        batch_config = ctx.load_batch_config()
        plan = await ctx.build_plan(batch_config)
        if as_json:
            emit_json(
                {
                    "batch_id": plan.batch_id,
                    "epochs": plan.epochs,
                    "cells": [
                        {
                            "cell_id": cell.cell_id,
                            "skipped": cell.skipped,
                            "skip_reason": cell.skip_reason,
                            "trials": len(cell.trials),
                        }
                        for cell in plan.cells
                    ],
                    "budget": {
                        "total_usd": plan.budget.total_usd,
                        "cap_usd": plan.budget.cap_usd,
                        "within_cap": plan.budget.within_cap,
                    },
                }
            )
        else:
            for cell in plan.cells:
                typer.echo("\t".join(_plan_row(cell)))
            cap = f"{plan.budget.cap_usd:.2f}" if plan.budget.cap_usd is not None else "none"
            typer.echo(
                f"cells: {len(plan.runnable_cells)} runnable, {len(plan.skipped_cells)} skipped; "
                f"worst-case spend {plan.budget.total_usd:.2f} USD (cap {cap} USD)"
            )
        return EXIT_SUCCESS


@batch_app.command("freeze")
def batch_freeze(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    batch: Path = BATCH_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Check the FR-FLOW-01 freeze guards and store the version matrix record."""
    run_coro(
        _batch_freeze(
            models,
            providers,
            batch,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
        )
    )


async def _batch_freeze(
    models: Path,
    providers: Path,
    batch: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
) -> int:
    settings = cli_settings(
        models, providers, batch, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        batch_config = ctx.load_batch_config()
        await _require_prices(ctx, batch_config)
        plan = await ctx.build_plan(batch_config)
        lint_ok = _lint_packs(ctx, batch_config)
        judge_facts = await ctx.judge_guard_facts(batch_config)
        freeze = await _freeze_record(ctx, plan, batch_config, judge_facts)
        guards = freeze_guards(
            plan,
            freeze,
            lint_passed=lint_ok,
            budget_approved=plan.budget.within_cap,
            judge_facts=judge_facts,
        )
        problems = [str(reason) for reason in guards.reasons.values()]
        if problems or not lint_ok:
            for problem in problems:
                typer.secho(f"freeze guard failed: {problem}", fg=typer.colors.RED, err=True)
            raise DomainError("batch freeze guards are not satisfied")

        move = BatchMachine().move(BatchState.FROZEN, freeze_guards=guards)
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        await ctx.events.append(
            batch_transition_event(plan.batch_id, move, ts=ts, actor="spleef-cli")
        )
        path = ctx.store_freeze(freeze.to_dict())
        typer.echo(f"batch {plan.batch_id} frozen")
        typer.echo(f"version matrix hash: {freeze.version_matrix_hash}")
        typer.echo(f"freeze record: {path}")
        return EXIT_SUCCESS


def _lint_packs(ctx: AppContext, batch_config: Any) -> bool:
    """Lint every pack of the batch; print issues, return the aggregate verdict."""
    ok = True
    for pack in ctx.discover_task_packs(batch_config):
        report = lint_task_pack_dir(pack.root)
        for issue in report.issues:
            if issue.severity == "error":
                ok = False
                typer.secho(f"error  {report.task_id}: {issue}", fg=typer.colors.RED, err=True)
    return ok


async def _require_prices(ctx: AppContext, batch_config: Any) -> None:
    """Refuse a batch whose models carry no explicit price: its cost cap could never trigger.

    A route without ``deployment.params.pricing`` is costed at zero, so every spend check passes.
    A free local model states that with zero prices.
    """
    unpriced = []
    for slug in (*batch_config.models, *batch_config.judges):
        spec = await ctx.model_registry.resolve(slug)
        if not isinstance(spec.deployment.params.get("pricing"), Mapping):
            unpriced.append(slug)
    if unpriced:
        raise DomainError(
            f"no deployment.params.pricing for {', '.join(unpriced)}: the batch cost cap cannot "
            "be enforced; give per-Mtok prices (0 for a free local model)"
        )


async def _freeze_record(
    ctx: AppContext, plan: Any, batch_config: Any, judge_facts: Mapping[str, JudgeGuardFacts]
) -> Any:
    """The freeze record of a plan: versions, digests and profiles of its inputs."""

    registry = ctx.provider_registry()
    runner_classes = ctx.runner_classes()
    shells = {cell.model.shell for cell in plan.runnable_cells}
    try:
        gateway_version = await ctx.gateway_admin().version()
    except Exception:
        gateway_version = "unavailable"
    instances = sorted(
        {
            instance
            for cell in plan.cells
            for instance in (*cell.match.agent.candidates, *cell.match.verifier.candidates)
        }
    )
    real_profiles = {instance: registry.isolation_profile(instance) for instance in instances}
    # Host, runtime and guest of every instance the batch may use, from the context's
    # one-per-run snapshot that the trials of this run record as well.
    environments = {instance: await ctx.environments().get(instance) for instance in instances}
    digests = {
        cell.task.template.ref: {instance: cell.task.template.digest for instance in instances}
        for cell in plan.runnable_cells
    }
    judges: dict[str, dict[str, Any]] = {}
    judge_reports: dict[str, str] = {}
    for slug in batch_config.judge_panel:
        spec = await ctx.model_registry.resolve(slug)
        source = spec.source
        judges[slug] = {
            "spec_version": spec.spec_version,
            "endpoint_id": make_endpoint_id(spec),
            "family": spec.family,
            "revision": getattr(source, "revision", None),
        }
        fact = judge_facts.get(slug)
        if fact is not None and fact.endpoint_id is not None and fact.report_id is not None:
            judge_reports[fact.endpoint_id] = fact.report_id
    return build_freeze_record(
        plan,
        gateway_version=gateway_version,
        price_table_version=batch_config.pricing_table,
        runner_versions={
            shell: getattr(runner_classes.get(shell), "version", "unknown") for shell in shells
        },
        template_digests=digests,
        isolation_profiles=real_profiles,
        judges=judges,
        judge_probe_reports=judge_reports,
        frozen_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        provider_environments=environments,
    )


@batch_app.command("run")
def batch_run(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    batch: Path = BATCH_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Run a frozen batch end to end and print the aggregate report.

    Exits 1 after printing the report when any runnable cell ended Pending, that is
    every trial of it ended failed_infra or invalid. Scored cells, cells in the
    manual-review queue and skipped cells do not fail the run.
    """
    run_coro(
        _batch_run(
            models,
            providers,
            batch,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
        )
    )


async def _batch_run(
    models: Path,
    providers: Path,
    batch: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
) -> int:
    settings = cli_settings(
        models, providers, batch, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    # Dial-out hosts connect to the gateway this run serves, before any provider is built.
    async with AppContext(settings) as ctx, serve_hostd_gateway(ctx) as missing_hosts:
        for host_id in missing_hosts:
            typer.secho(
                f"warning: hostd host {host_id} did not dial in; its instances are unreachable",
                fg=typer.colors.YELLOW,
                err=True,
            )
        check_account_urls(ctx)
        batch_config = ctx.load_batch_config()
        await _require_prices(ctx, batch_config)
        plan = await ctx.build_plan(batch_config)
        gateway_url = ctx.gateway_data_url()
        lint_ok = _lint_packs(ctx, batch_config)
        judge_facts = await ctx.judge_guard_facts(batch_config)
        freeze = await _freeze_record(ctx, plan, batch_config, judge_facts)
        scheduler = await ctx.build_scheduler()
        for warning in ctx.preflight_warnings:
            typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
        if ctx.preflight_bridges:
            typer.secho(
                "warning: S5 isolation probes waived for "
                + ", ".join(ctx.preflight_bridges)
                + " (the adapters ship prose probe descriptions; see the report)",
                fg=typer.colors.YELLOW,
                err=True,
            )
        runner = ctx.make_trial_runner(
            gateway_url=gateway_url,
            judges=await ctx.build_judges(batch_config, gateway_url),
            target_family=(await ctx.model_registry.resolve(batch_config.models[0])).family,
            versions_by_endpoint=await ctx.trial_version_seeds(plan, freeze),
            allow_single_judge_vendor=batch_config.allow_single_judge_vendor,
            judge_max_parallel_per_vendor=batch_config.judge_max_parallel_per_vendor,
            agent_judge=await ctx.build_agent_judge(batch_config, plan, gateway_url),
        )
        judges_note = ", ".join(sorted(batch_config.judges))
        if judges_note:
            typer.echo(f"judge panel: {judges_note}")
        registry = ctx.provider_registry()
        profiles = {name: registry.isolation_profile(name) for name in registry.sandbox_instances()}
        driver = BatchDriver(
            plan=plan,
            freeze=freeze,
            executor=runner,
            scheduler=scheduler,
            leases=ctx.lease_manager(),
            trials=ctx.trials,
            grades=ctx.grades,
            events=ctx.events,
            endpoint_states=StoredEndpointStates(ctx.endpoints),
            isolation_profiles=profiles,
            ledger=CostLedger(ctx.db),
        )
        endpoint_ids = sorted({cell.model.endpoint_id for cell in plan.runnable_cells})
        manager = ctx.endpoint_manager()
        # The freeze guards run before any endpoint is warmed or retired: a batch that may
        # not start leaves its endpoints as they were, so it can be fixed and rerun. A judge
        # whose endpoint is not admitted (probe_failed, route deleted) blocks here, before
        # trials spend agent tokens on judge calls that would 404.
        driver.freeze(
            lint_passed=lint_ok,
            budget_approved=plan.budget.within_cap,
            judge_facts=judge_facts,
        )
        # The gateway holds routes in memory: a restart since the probe dropped them.
        judge_ids = {fact.endpoint_id for fact in judge_facts.values() if fact.endpoint_id}
        await manager.publish_routes(sorted(set(endpoint_ids) | judge_ids))
        if batch_config.endpoint_policy.warm_before_run:
            warm = await manager.warm(endpoint_ids, 1)
            for endpoint_id, warm_result in sorted(warm.items()):
                typer.echo(f"warm {endpoint_id}: {warm_result.state.value}")
        run_result: BatchRunResult | None = None

        # The owner lease is how the resident service tells this process died (Aborted).
        owner = BatchOwner(
            ctx.db,
            plan.batch_id,
            holder=f"{os.uname().nodename}:{os.getpid()}",
            clock=SystemClock(),
            ttl_s=30.0,
        )
        try:
            run_result = await owner.hold(driver.run)
        finally:
            if batch_config.endpoint_policy.retire_after:
                policy = cast("TeardownMode", batch_config.endpoint_policy.retire_after)
                for endpoint_id in endpoint_ids:
                    try:
                        handle = await manager.retire(
                            endpoint_id,
                            policy,
                            engine_logs=EngineLogStore(
                                ctx.settings.state_dir / "endpoint-logs", ctx.secrets
                            ),
                        )
                        typer.echo(f"retire {endpoint_id}: {handle.state.value}")
                    except SpleefError as exc:
                        typer.secho(
                            f"warning: retire {endpoint_id} failed: {exc.message}",
                            fg=typer.colors.YELLOW,
                            err=True,
                        )
        ctx.store_freeze(freeze.to_dict())
        assert run_result is not None  # set by driver.run() above
        typer.echo("")
        typer.echo(run_result.report.to_markdown())
        for alert in run_result.alerts:
            typer.secho(f"scheduler alert: {alert}", fg=typer.colors.YELLOW, err=True)
        manual_note = _manual_cells_note(run_result.report, judged=bool(batch_config.judges))
        if manual_note is not None:
            typer.secho(manual_note, fg=typer.colors.YELLOW, err=True)

        frozen_specs = [await ctx.model_registry.resolve(slug) for slug in batch_config.models]
        moved = await verify_mirrors(
            frozen_specs,
            ctx.hf,
            ctx.events,
            batch_id=plan.batch_id,
            ts=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        for slug in moved:
            typer.secho(
                f"incident: the HF mirror of {slug} no longer resolves to its frozen commit",
                fg=typer.colors.RED,
                err=True,
            )
        # Trial rows are projections of the event log; a row the log does not derive is a bug.
        projection = await verify_projection(ctx.events, ctx.db, batch_id=plan.batch_id)
        typer.echo(f"event projection: {projection.checked} trial row(s) checked")
        if not projection.ok:
            for mismatch in projection.mismatches:
                typer.secho(
                    f"projection mismatch {mismatch.trial_id}: row {mismatch.db_state}, "
                    f"events {mismatch.event_state} {mismatch.error or ''}".rstrip(),
                    fg=typer.colors.RED,
                    err=True,
                )
        unfinished = _pending_cells_error(run_result.report)
        if unfinished is not None:
            raise DomainError(unfinished)
        return EXIT_DOMAIN if moved or not projection.ok else EXIT_SUCCESS


def _manual_cells_note(report: BatchReport, *, judged: bool) -> str | None:
    """What to do about cells waiting in the manual-review queue, else None."""
    manual = [cell for cell in report.build_cells() if cell.status == CellStatus.MANUAL]
    if not manual:
        return None
    why = (
        "a verification needs a human decision"
        if judged
        else "no judge panel is configured, so llm_judge rubric items stay inconclusive"
    )
    return (
        f"note: {len(manual)} cell(s) wait in the manual-review queue: {why}. Add judges "
        "to batch.yaml and verify again with `spleef trials resume --batch-id "
        f"{report.batch_id} --trial-id <id> --reviewer <you> --reason <why> --batch "
        "<batch.yaml>`, or record a decision with `spleef trials resolve` "
        f"(trial ids: `spleef trials list --batch-id {report.batch_id}`)"
    )


def _pending_cells_error(report: BatchReport) -> str | None:
    """The failure line of a run that left runnable cells without a result, else None.

    A Pending cell has no counted trial and none waiting for a human, so every trial of
    it ended failed_infra or invalid. Scored, Manual (the review queue) and Skip cells
    are results.
    """
    cells = report.build_cells()
    pending = {cell.cell_id for cell in cells if cell.status == CellStatus.PENDING}
    if not pending:
        return None
    runnable = sum(1 for cell in cells if cell.status != CellStatus.SKIP)
    states = Counter(
        str(trial.state)
        for trial in report.trials
        if cell_id_for(trial.task_id, trial.model, trial.shell) in pending
    )
    trials = ", ".join(f"{count} {state}" for state, count in sorted(states.items()))
    return (
        f"{len(pending)} of {runnable} runnable cell(s) ended Pending: their trials ended "
        f"failed_infra or invalid ({trials}); see `spleef trials list --batch-id "
        f"{report.batch_id}` for the reasons"
    )


_RELEASE_OPT = typer.Option(
    None, "--release", help="also write the release package (drill-down, manifests) here"
)
_BILL_OPT = typer.Option(None, "--bill", help="billing export file to import before reconciling")
_ACCOUNT_OPT = typer.Option(
    None, "--account", help="model account that produced the bill (providers.yaml model_accounts)"
)


@batch_app.command("costs")
def batch_costs(
    batch_id: str = typer.Option(..., "--batch-id"),
    bill: Path | None = _BILL_OPT,
    account: str | None = _ACCOUNT_OPT,
    period: str = typer.Option("", "--period", help="billing period of that bill, e.g. 2026-11"),
    tolerance: float = typer.Option(0.05, "--tolerance"),
    providers: Path = PROVIDERS_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """Show the batch cost ledger by kind and reconcile it with the vendor bill (FR-OPS-04)."""
    bill_text = None if bill is None else bill.read_text(encoding="utf-8")

    async def run() -> int:
        if (bill_text is None) != (account is None):
            raise UsageError(
                "--bill and --account go together: the account's model provider parses the bill"
            )
        async with AppContext(store_settings(store_url, events_url, state_dir, providers)) as ctx:
            ledger = CostLedger(ctx.db)
            if bill_text is not None and account is not None:
                provider = _billing_provider(ctx, account)
                try:
                    imported = await ledger.import_bill(
                        provider.parse_bill(bill_text),
                        batch_id=batch_id,
                        period=period or batch_id[:7],
                        account=account,
                    )
                except ValueError as exc:
                    raise DomainError(f"bill import failed: {exc}") from exc
                typer.echo(f"imported {len(imported)} bill line(s)", err=True)
            report = await ledger.reconcile(batch_id, tolerance=tolerance)
            rows = [
                {
                    "kind": str(kind.kind),
                    "ledger_usd": round(kind.ledger_usd, 6),
                    "bill_usd": round(kind.bill_usd, 6),
                    "relative_difference": kind.relative_difference,
                    "ok": kind.ok,
                }
                for kind in report.kinds
            ]
            if as_json:
                payload = {"batch_id": batch_id, "tolerance": tolerance, "ok": report.ok}
                typer.echo(json.dumps({**payload, "kinds": rows}, indent=2))
            else:
                for row in rows:
                    verdict = "ok" if row["ok"] else "MISMATCH"
                    typer.echo(
                        f"{row['kind']:<8} ledger {row['ledger_usd']:.4f} USD  "
                        f"bill {row['bill_usd']:.4f} USD  {verdict}"
                    )
            return EXIT_SUCCESS if report.ok else EXIT_DOMAIN

    run_coro(run())


def _billing_provider(ctx: AppContext, account: str) -> ModelEndpointProvider:
    """The account's model provider, checked for the billing-parse capability first.

    Resolution failures and a missing capability are usage errors (exit 2) raised
    before anything is imported, so a refused import never leaves partial entries.
    """
    try:
        provider = ctx.provider_registry().model_provider(account)
    except ProviderNotFoundError as exc:
        raise UsageError(str(exc)) from exc
    if not provider.supports_billing:
        raise UsageError(
            f"model account {account!r} (adapter {provider.name}) does not support "
            "billing import: the provider declares no parse_bill capability"
        )
    return provider


@batch_app.command("report")
def batch_report(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    batch: Path = BATCH_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
    release: Path | None = _RELEASE_OPT,
) -> None:
    """Aggregate the stored trial results into the batch report."""
    run_coro(
        _batch_report(
            models,
            providers,
            batch,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            as_json,
            release,
        )
    )


def _write_release(directory: Path, files: Mapping[str, str]) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, content in sorted(files.items()):
        path = directory / name
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written


async def _batch_report(
    models: Path,
    providers: Path,
    batch: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    as_json: bool,
    release: Path | None = None,
) -> int:
    settings = cli_settings(
        models, providers, batch, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        batch_config = ctx.load_batch_config()
        batch_id = batch_config.batch
        results: list[TrialResult] = []
        trial_rows = await ctx.trials.list_by_batch(batch_id)
        grades_by_trial: dict[str, list[GradeRow]] = {}
        for row in trial_rows:
            grade_rows = await ctx.grades.list_by_trial(row.batch_id, row.trial_id)
            grades_by_trial[row.trial_id] = grade_rows
            record: Mapping[str, Any] = {
                "trial_id": row.trial_id,
                "state": row.state,
                "validity": row.validity,
                "grades": [dict(grade.payload) for grade in grade_rows],
                "extensions": dict(row.extensions or {}),
            }
            results.append(TrialResult.from_record(record))
        try:
            plan = await ctx.build_plan(batch_config)
            skips = plan.skips()
        except (CliError, SpleefError):
            skips = {}
        report = BatchReport(
            batch_id=batch_id,
            trials=tuple(results),
            skips=skips,
            generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        if as_json:
            emit_json(report.to_dict())
        else:
            typer.echo(report.to_markdown())
        if release is not None:
            freeze = ctx.load_stored_freeze(batch_id)
            probe_rows = {}
            for report_id in ((freeze or {}).get("probe_report_ids") or {}).values():
                probe_row = await ctx.probe_reports.get(str(report_id))
                if probe_row is not None:
                    probe_rows[str(report_id)] = probe_row
            benchmarks = {}
            for endpoint_id in sorted(map(str, (freeze or {}).get("probe_report_ids") or {})):
                benchmark = await ctx.benchmarks.latest(endpoint_id)
                if benchmark is not None:
                    benchmarks[endpoint_id] = benchmark
            specs = {}
            for slug in sorted({row.model for row in trial_rows}):
                spec = await ctx.model_registry.get_latest(slug)
                if spec is not None:
                    specs[slug] = spec
            files = build_release(
                ReleaseInputs(
                    report=report,
                    trials=trial_rows,
                    grades=grades_by_trial,
                    events=await ctx.events.read(batch_id),
                    freeze=freeze,
                    probe_reports=probe_rows,
                    models=specs,
                    judges=list(batch_config.judges),
                    costs=await CostLedger(ctx.db).reconcile(batch_id),
                    benchmarks=benchmarks,
                )
            )
            for path in _write_release(release, files):
                typer.echo(f"release: {path}", err=True)
        return EXIT_SUCCESS
