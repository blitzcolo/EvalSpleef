"""``spleef models``: register, attach, probe, bench, warm, retire, list and tickets.

Registration writes the immutable model registry; every later command reads specs back from it.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from evalspleef.control.bench import (
    API_NOTE,
    SELF_SERVED_NOTE,
    BenchPlan,
    BenchRunner,
    MonotonicClock,
    bench_id_for,
    gateway_sampler,
    hourly_price,
    parse_shape,
    raw_record,
    save,
)
from evalspleef.control.bench.report import bench_markdown, facts_line
from evalspleef.control.endpoints import EngineLogStore, make_endpoint_id, probe_failures
from evalspleef.control.probes import SystemClock
from evalspleef.spi.model import (
    EndpointState,
    HFSource,
    ModelSpec,
    VendorSource,
)

from ._shared import (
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
    emit_table,
    run_coro,
)
from .context import (
    AppContext,
    deployment_version_fields,
)
from .errors import EXIT_SUCCESS, EXIT_USAGE, DomainError, UsageError

__all__ = ["models_app"]

models_app = typer.Typer(no_args_is_help=True)

_MODEL_FILTER_OPT = typer.Option([], "--model", help="restrict the command to these slugs")


def _select_specs(ctx: AppContext, only: Sequence[str]) -> list[ModelSpec]:
    specs = ctx.load_model_specs()
    if not only:
        return specs
    by_slug = {spec.slug: spec for spec in specs}
    missing = [slug for slug in only if slug not in by_slug]
    if missing:
        raise UsageError(f"unknown model(s) {missing} in models.yaml")
    return [by_slug[slug] for slug in only]


async def _registered_specs(ctx: AppContext, only: Sequence[str]) -> list[ModelSpec]:
    """Specs from the immutable registry (the source of truth after registration)."""
    selected = _select_specs(ctx, only)
    registered: list[ModelSpec] = []
    for spec in selected:
        stored = await ctx.model_registry.get(spec.slug, spec.spec_version)
        if stored is None:
            raise DomainError(
                f"model {spec.slug}@{spec.spec_version} is not registered; "
                f"run 'spleef models register' first"
            )
        registered.append(stored)
    return registered


@models_app.command("register")
def models_register(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    model: list[str] = _MODEL_FILTER_OPT,
) -> None:
    """Validate and register each model of models.yaml; deploy or open an operator ticket."""
    run_coro(
        _models_register(
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            model,
        )
    )


async def _models_register(
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    model: Sequence[str],
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        check_account_urls(ctx)
        manager = ctx.endpoint_manager()
        rejected: list[str] = []
        for spec in _select_specs(ctx, model):
            handle = await manager.register(spec)
            state = handle.state.value
            typer.echo(f"{spec.slug}@{spec.spec_version}  {handle.endpoint_id}  {state}")
            if handle.state is EndpointState.REJECTED:
                for failure in handle.observed.get("failures", ()):
                    typer.echo(f"  REJECTED {failure}")
                rejected.append(spec.slug)
        if rejected:
            raise DomainError(f"registration rejected: {', '.join(rejected)}")
        return EXIT_SUCCESS


@models_app.command("attach")
def models_attach(
    endpoint_id: str = typer.Option(..., "--endpoint-id"),
    base_url: str = typer.Option(..., "--base-url"),
    upstream_model: str = typer.Option(..., "--model", help="upstream model name"),
    deployment_id: str | None = typer.Option(None, "--deployment-id"),
    operator: str | None = typer.Option(None, "--operator"),
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Attach an operator-deployed endpoint (assisted mode), then probe it."""
    run_coro(
        _models_attach(
            endpoint_id,
            base_url,
            upstream_model,
            deployment_id,
            operator,
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
        )
    )


async def _models_attach(
    endpoint_id: str,
    base_url: str,
    upstream_model: str,
    deployment_id: str | None,
    operator: str | None,
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        manager = ctx.endpoint_manager()
        operator_input = {"base_url": base_url, "model": upstream_model}
        if deployment_id:
            operator_input["deployment_id"] = deployment_id
        if operator:
            operator_input["operator"] = operator
        handle = await manager.attach(endpoint_id, operator_input)
        report = await manager.latest_report(endpoint_id)
        failures = (
            probe_failures(report, handle.model.roles)
            if report is not None
            else ["no probe report was produced"]
        )
        typer.echo(f"{handle.endpoint_id}  {handle.state.value}")
        if failures:
            raise DomainError(f"attach probe failed for {endpoint_id}: {', '.join(failures)}")
        return EXIT_SUCCESS


@models_app.command("probe")
def models_probe(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    model: list[str] = _MODEL_FILTER_OPT,
) -> None:
    """Run the P-01..P-15 capability probe suite through the gateway for each model."""
    run_coro(
        _models_probe(
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            model,
        )
    )


async def _models_probe(
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    model: Sequence[str],
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        check_account_urls(ctx)
        manager = ctx.endpoint_manager()
        failed: list[str] = []
        for spec in await _registered_specs(ctx, model):
            endpoint_id = make_endpoint_id(spec)
            report = await manager.probe(endpoint_id)
            passed = sum(1 for check in report.checks if check.passed)
            failures = probe_failures(report, spec.roles)
            typer.echo(
                f"{spec.slug}  {endpoint_id}  probes {passed}/{len(report.checks)} passed"
                f"  report {report.report_id}"
            )
            for check in report.checks:
                if not check.passed:
                    typer.echo(f"  FAIL {check.probe_id}: {check.detail}")
            if failures:
                failed.append(f"{spec.slug} (required {', '.join(failures)} missing)")
        if failed:
            raise DomainError(f"probe failed: {'; '.join(failed)}")
        return EXIT_SUCCESS


_SHAPE_OPT = typer.Option(
    ["2048x128"], "--shape", help="INPUTxOUTPUT tokens of the single-request phase"
)
_SWEEP_SHAPE_OPT = typer.Option(
    [], "--sweep-shape", help="INPUTxOUTPUT tokens of the sweep (default: the first --shape)"
)


@models_app.command("bench")
def models_bench(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    model: list[str] = _MODEL_FILTER_OPT,
    shape: list[str] = _SHAPE_OPT,
    sweep_shape: list[str] = _SWEEP_SHAPE_OPT,
    repeats: int = typer.Option(3, "--repeats", min=1, help="single requests per shape"),
    concurrency: str = typer.Option(
        "1,2,4,8,16", "--concurrency", help="rising sweep levels, comma separated"
    ),
    requests_per_worker: int = typer.Option(
        4, "--requests-per-worker", min=1, help="requests each sweep worker sends back to back"
    ),
    seed: int | None = typer.Option(
        None, "--seed", help="prompt seed (random when unset; always recorded)"
    ),
    price_per_hour: float | None = typer.Option(
        None, "--price-per-hour", help="hourly price of the endpoint (default: models.yaml)"
    ),
    budget_usd: float = typer.Option(5.0, "--budget-usd", help="spend cap of the bench key"),
    timeout_s: float = typer.Option(600.0, "--timeout", help="per-request timeout in seconds"),
    ignore_eos: bool = typer.Option(
        False, "--ignore-eos", help="ask the engine to ignore EOS (self-served engines)"
    ),
    as_json: bool = JSON_OPT,
) -> None:
    """Measure TTFT, ITL, TPOT, E2E and throughput through the gateway; store the raw samples."""
    try:
        levels = tuple(int(part) for part in concurrency.split(",") if part.strip())
        plan_template = BenchPlan(
            shapes=tuple(parse_shape(text) for text in shape),
            seed=seed if seed is not None else secrets.randbits(31),
            single_repeats=repeats,
            sweep_shapes=tuple(parse_shape(text) for text in sweep_shape),
            concurrency=levels,
            requests_per_worker=requests_per_worker,
            request_timeout_s=timeout_s,
            ignore_eos=ignore_eos,
        )
    except ValueError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_USAGE) from None
    run_coro(
        _models_bench(
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            model,
            plan_template,
            price_per_hour,
            budget_usd,
            as_json,
        )
    )


_BENCHABLE = frozenset(
    {EndpointState.READY, EndpointState.WARM, EndpointState.SLEEPING, EndpointState.DEGRADED}
)
"""Endpoint states with a published gateway route."""


def _bench_facts(
    spec: ModelSpec,
    observed: Mapping[str, Any],
    gateway_version: str,
    price_per_hour: float | None,
) -> dict[str, Any]:
    """Hardware, engine and model facts of the endpoint at measurement time."""
    params = spec.deployment.params
    source = spec.source
    hf = source if isinstance(source, HFSource) else None
    return {
        "model": f"{spec.slug}@{spec.spec_version}",
        "serving": "self-served" if hf else "api",
        "note": SELF_SERVED_NOTE if hf else API_NOTE,
        "model_source": "huggingface" if hf else "vendor",
        "hf_repo": hf.repo if hf else None,
        "model_revision": hf.revision if hf else None,
        "vendor_model_id": source.model_id if isinstance(source, VendorSource) else None,
        "deployment_adapter": spec.deployment.adapter,
        **deployment_version_fields(spec, observed),
        "gpu_count": params.get("gpu_count"),
        "quantization": params.get("quantization"),
        "engine_extra_args": params.get("engine_extra_args"),
        "context_length": params.get("context_length"),
        "max_concurrency": params.get("max_concurrency"),
        "kv_pool_tokens": observed.get("kv_pool_tokens"),
        "gateway_version": gateway_version,
        "price_per_hour_usd": price_per_hour,
    }


async def _models_bench(
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    model: Sequence[str],
    plan: BenchPlan,
    price_per_hour: float | None,
    budget_usd: float,
    as_json: bool,
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        check_account_urls(ctx)
        admin = ctx.gateway_admin()
        gateway_version = await admin.version()
        documents: list[dict[str, Any]] = []
        empty: list[str] = []
        for spec in await _registered_specs(ctx, model):
            endpoint_id = make_endpoint_id(spec)
            row = await ctx.endpoints.get(endpoint_id)
            if row is None:
                raise DomainError(f"{spec.slug}: no endpoint {endpoint_id}; register it first")
            if EndpointState(row.state) not in _BENCHABLE:
                raise DomainError(
                    f"{spec.slug}: endpoint {endpoint_id} is {row.state}; the gateway route is "
                    "published when the probe passes, run 'spleef models probe' first"
                )
            price = price_per_hour if price_per_hour is not None else hourly_price(spec)
            created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            bench_id = bench_id_for(endpoint_id, created_at, plan.seed)

            def progress(shape: Any, level: Any, slug: str = spec.slug) -> None:
                typer.echo(
                    f"{slug} {shape.label()} c={level.concurrency}: "
                    f"{level.ok}/{level.requests} ok, system decode "
                    f"{level.system_decode_tok_s or 0.0:.1f} tok/s",
                    err=True,
                )

            gateway_trial_id = f"bench-{bench_id}"
            async with gateway_sampler(
                admin,
                gateway_url=ctx.gateway_data_url(),
                endpoint_id=endpoint_id,
                trial_id=gateway_trial_id,
                plan=plan,
                budget_usd=budget_usd,
                clock=MonotonicClock(),
                wall_clock=SystemClock(),
            ) as sampler:
                samples = await BenchRunner(
                    plan, sampler, model_name=endpoint_id, on_level=progress
                ).run()
            raw = raw_record(
                bench_id=bench_id,
                endpoint_id=endpoint_id,
                model_name=endpoint_id,
                created_at=created_at,
                plan=plan,
                samples=samples,
                price_per_hour_usd=price,
                clock="time.perf_counter (client, through the gateway)",
                gateway_trial_id=gateway_trial_id,
            )
            saved = await save(
                raw,
                facts=_bench_facts(spec, row.observed, gateway_version, price),
                directory=ctx.settings.state_dir / "bench",
                repository=ctx.benchmarks,
            )
            document = saved.row.result
            documents.append(document)
            if not any(s.sample.ok for s in samples if s.phase == "single"):
                empty.append(spec.slug)
            if not as_json:
                typer.echo(f"## {spec.slug} ({endpoint_id}) benchmark {bench_id}")
                typer.echo("")
                typer.echo(facts_line(document["facts"]) + ".")
                typer.echo(str(document["facts"].get("note")) + ".")
                typer.echo("")
                for line in bench_markdown(document):
                    typer.echo(line)
            typer.echo(f"raw samples: {saved.raw_path}", err=True)
            typer.echo(f"result: {saved.result_path}", err=True)
        if as_json:
            emit_json(documents)
        if empty:
            raise DomainError(f"no single request succeeded: {', '.join(empty)}")
        return EXIT_SUCCESS


@models_app.command("warm")
def models_warm(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    model: list[str] = _MODEL_FILTER_OPT,
) -> None:
    """Wake and health-check each endpoint until it answers through the gateway."""
    run_coro(
        _models_warm(
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            model,
        )
    )


async def _models_warm(
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    model: Sequence[str],
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        check_account_urls(ctx)
        manager = ctx.endpoint_manager()
        endpoint_ids = [make_endpoint_id(spec) for spec in await _registered_specs(ctx, model)]
        results = await manager.warm(endpoint_ids, 1)
        cold: list[str] = []
        for endpoint_id in endpoint_ids:
            result = results[endpoint_id]
            typer.echo(
                f"{endpoint_id}  {result.state.value}  replicas {result.replicas_required}"
                + (f"  cold_start {result.cold_start_s:.1f}s" if result.cold_start_s else "")
            )
            if result.state is not EndpointState.WARM:
                cold.append(endpoint_id)
        if cold:
            raise DomainError(f"warm failed (not warm): {', '.join(cold)}")
        return EXIT_SUCCESS


@models_app.command("retire")
def models_retire(
    policy: str = typer.Option("sleep", "--policy", help="sleep or terminate"),
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    model: list[str] = _MODEL_FILTER_OPT,
) -> None:
    """Scale down (sleep) or shut down (terminate) each endpoint after a batch."""
    if policy not in ("sleep", "terminate"):
        raise UsageError("--policy must be 'sleep' or 'terminate'")
    run_coro(
        _models_retire(
            policy,
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            model,
        )
    )


async def _models_retire(
    policy: str,
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    model: Sequence[str],
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        manager = ctx.endpoint_manager()
        for spec in await _registered_specs(ctx, model):
            endpoint_id = make_endpoint_id(spec)
            handle = await manager.retire(
                endpoint_id,
                policy,  # type: ignore[arg-type]
                engine_logs=EngineLogStore(ctx.settings.state_dir / "endpoint-logs", ctx.secrets),
            )
            typer.echo(f"{endpoint_id}  {handle.state.value}")
        return EXIT_SUCCESS


@models_app.command("list")
def models_list(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """List registered model endpoints from the result store."""
    run_coro(
        _models_list(
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            as_json,
        )
    )


async def _models_list(
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    as_json: bool,
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        rows: list[Mapping[str, Any]] = []
        for state in EndpointState:
            for row in await ctx.endpoints.list_by_state(state.value):
                rows.append(
                    {
                        "endpoint_id": row.endpoint_id,
                        "model": f"{row.model_slug}@{row.model_spec_version}",
                        "adapter": row.adapter,
                        "account": row.account,
                        "state": row.state,
                        "probe_report": row.observed.get("report_id"),
                        "created_at": row.created_at,
                        "retired_at": row.retired_at,
                    }
                )
        rows = sorted(rows, key=lambda row: str(row["endpoint_id"]))
        if as_json:
            emit_json(rows)
        else:
            if not rows:
                typer.echo("no endpoints registered")
            emit_table(
                ["endpoint", "model", "adapter", "account", "state", "probe report"],
                [
                    (
                        row["endpoint_id"],
                        row["model"],
                        row["adapter"],
                        row["account"],
                        row["state"],
                        row["probe_report"] or "-",
                    )
                    for row in rows
                ],
            )
        return EXIT_SUCCESS


@models_app.command("tickets")
def models_tickets(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
    open_only: bool = typer.Option(True, "--open/--all", help="show only open tickets"),
) -> None:
    """List operator tickets (deploy/scale/teardown) of the registered endpoints."""
    run_coro(
        _models_tickets(
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
            as_json,
            open_only,
        )
    )


async def _models_tickets(
    models: Path,
    providers: Path,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    as_json: bool,
    open_only: bool,
) -> int:
    settings = cli_settings(
        models, providers, None, tasks_dir, templates_registry, store_url, events_url, state_dir
    )
    async with AppContext(settings) as ctx:
        rows: list[Mapping[str, Any]] = []
        for state in EndpointState:
            for endpoint in await ctx.endpoints.list_by_state(state.value):
                for ticket in await ctx.tickets.list_by_endpoint(endpoint.endpoint_id):
                    if open_only and ticket.status != "open":
                        continue
                    rows.append(
                        {
                            "ticket_id": ticket.ticket_id,
                            "endpoint_id": ticket.endpoint_id,
                            "kind": ticket.kind,
                            "status": ticket.status,
                            "operator": ticket.operator,
                            "opened_at": ticket.opened_at,
                        }
                    )
        if as_json:
            emit_json(rows)
        else:
            if not rows:
                typer.echo("no tickets")
            emit_table(
                ["ticket", "endpoint", "kind", "status", "operator", "opened"],
                [
                    (
                        row["ticket_id"],
                        row["endpoint_id"],
                        row["kind"],
                        row["status"],
                        row["operator"] or "-",
                        row["opened_at"],
                    )
                    for row in rows
                ],
            )
        return EXIT_SUCCESS
