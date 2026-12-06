"""``spleef service`` — the resident control-plane service and its read-only views.

``serve`` runs :class:`~evalspleef.control.service.ResidentService` until SIGTERM or SIGINT:
the scheduled duties under a single-leader lease in the store. ``status`` shows the lease and
the projected batch states, ``alerts`` lists the raised alerts, ``metrics`` computes a batch's
throughput and sandbox start latency from its events (NFR-04/06).
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import typer

from evalspleef.control.leases import LeaseManager
from evalspleef.control.probes.clock import SystemClock, iso_utc
from evalspleef.control.service import (
    ALERT_STREAM,
    AlertLog,
    BatchOwnerLeases,
    Duties,
    Duty,
    DutyConfig,
    LeaderLease,
    ResidentService,
    ServiceStores,
    alerts_in,
    batch_metrics,
)
from evalspleef.control.store import BatchStateRepository

from ._shared import EVENTS_OPT, JSON_OPT, STATE_OPT, STORE_OPT, emit_json, emit_table, run_coro
from .context import AppContext, Settings
from .errors import EXIT_SUCCESS


def without_password(url: str) -> str:
    """``url`` with any password replaced by ``***``, for logs (AGENTS rule 5)."""
    parts = urlsplit(url)
    if parts.password is None:
        return url
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit(parts._replace(netloc=f"{parts.username}:***@{host}"))


__all__ = ["service_app"]

service_app = typer.Typer(no_args_is_help=True)

_MODELS_OPT = typer.Option(Path("config/models.yaml"), "--models", help="models.yaml path")
_PROVIDERS_OPT = typer.Option(
    Path("config/providers.yaml"), "--providers", help="providers.yaml path"
)
_ACTOR = "control-service"


def _settings(
    models: Path, providers: Path | None, store: str | None, events: str | None, state: Path | None
) -> Settings:
    return Settings.from_options(
        models=models,
        providers=providers,
        batch=None,
        tasks_dir=Path("tasks"),
        templates_registry=None,
        store_url=store,
        events_url=events,
        state_dir=state,
    )


@service_app.command("serve")
def serve(
    models: Path = _MODELS_OPT,
    providers: Path = _PROVIDERS_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    tick_s: float = typer.Option(5.0, "--tick-s", min=0.1, help="leader check period"),
    leader_ttl_s: float = typer.Option(30.0, "--leader-ttl-s", min=1.0),
    reap_interval_s: float = typer.Option(600.0, "--reap-interval-s", min=1.0),
    orphan_after_s: int = typer.Option(
        4200, "--orphan-after-s", min=1, help="age past which a batch's sandbox is an orphan"
    ),
    max_pause_s: int = typer.Option(1800, "--max-pause-s", min=1),
) -> None:
    """Run the resident service: ticket and pause expiry, reaping, health, alerts."""
    settings = _settings(
        models, providers if providers.is_file() else None, store_url, events_url, state_dir
    )
    run_coro(_serve(settings, tick_s, leader_ttl_s, reap_interval_s, orphan_after_s, max_pause_s))


async def _serve(
    settings: Settings,
    tick_s: float,
    leader_ttl_s: float,
    reap_interval_s: float,
    orphan_after_s: int,
    max_pause_s: int,
) -> int:
    clock = SystemClock()

    def log(message: str) -> None:
        typer.echo(f"{iso_utc(clock.now())} {message}")

    holder = f"{socket.gethostname()}:{os.getpid()}"
    async with AppContext(settings) as ctx:
        alerts = AlertLog(ctx.events, clock=clock, actor=_ACTOR)
        stores = ServiceStores(
            events=ctx.events,
            batches=BatchStateRepository(ctx.db),
            trials=ctx.trials,
            grades=ctx.grades,
            hosts=ctx.hosts,
            endpoints=ctx.endpoints,
            owners=BatchOwnerLeases(ctx.db, holder=f"{_ACTOR}:{holder}", clock=clock),
        )
        lease_manager = None
        endpoint_manager = None
        if settings.providers_path is not None:
            # A live trial never outlives its TTL; the service owns no leases, so the
            # orphan age is the whole threshold.
            lease_manager = LeaseManager(
                ctx.providers,
                ctx.lease_rows,
                ctx.events,
                now=lambda: datetime.fromtimestamp(clock.now(), UTC),
                default_ttl_s=orphan_after_s,
                orphan_grace_s=0,
            )
            endpoint_manager = ctx.endpoint_manager(clock=clock, idle_alert=alerts.endpoint_idle)
        else:
            log("no providers config: reaping and endpoint duties are off")
        duties = Duties(
            stores,
            alerts=alerts,
            clock=clock,
            endpoint_manager=endpoint_manager,
            lease_manager=lease_manager,
            hf_token_expiry=ctx.hf_token_expiry(),
            config=DutyConfig(max_pause_s=max_pause_s),
        )
        service = ResidentService(
            leader=LeaderLease(
                ctx.db,
                holder=holder,
                clock=clock,
                ttl_s=leader_ttl_s,
            ),
            duties=[
                Duty("project", 15.0, duties.project),
                Duty("abort-dead", 15.0, duties.abort_dead),
                Duty("expire-tickets", 300.0, duties.expire_tickets),
                Duty("refresh-endpoints", 60.0, duties.refresh_endpoints),
                Duty("expire-paused", 60.0, duties.expire_paused),
                Duty("reap", reap_interval_s, duties.reap_orphans),
                Duty("health", 60.0, duties.health),
                Duty("scan", 60.0, duties.scan),
            ],
            clock=clock,
            notices=alerts,
            on_leadership=duties.on_leadership,
            log=log,
            tick_s=tick_s,
        )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
        log(f"serving store {without_password(settings.store_url)}")
        await service.run(stop)
        log("stopped")
    return EXIT_SUCCESS


@service_app.command("status")
def status(
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """Show the control lease holder and the projected batch states."""

    async def run() -> int:
        settings = _settings(Path("config/models.yaml"), None, store_url, events_url, state_dir)
        async with AppContext(settings) as ctx:
            lease = await ctx.db.fetch_one("SELECT * FROM service_lease WHERE name = 'control'")
            rows = await BatchStateRepository(ctx.db).list_all()
            if as_json:
                emit_json({"lease": lease, "batches": [asdict(row) for row in rows]})
                return EXIT_SUCCESS
            if lease is None:
                typer.echo("leader: none (no service has run against this store)")
            elif float(lease["expires_at"]) <= SystemClock().now():
                expired = iso_utc(float(lease["expires_at"]))
                typer.echo(f"leader: none (last holder {lease['holder']}, lease ended {expired})")
            else:
                expires = iso_utc(float(lease["expires_at"]))
                typer.echo(f"leader: {lease['holder']} (lease expires {expires})")
            emit_table(
                ["batch", "state", "endpoints", "last seq", "updated"],
                [
                    (r.batch_id, r.state, ",".join(r.endpoint_ids) or "-", r.last_seq, r.updated_at)
                    for r in rows
                ],
            )
            return EXIT_SUCCESS

    run_coro(run())


@service_app.command("alerts")
def alerts(
    kind: str | None = typer.Option(None, "--kind", help="only this alert kind"),
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """List the alerts the service raised (FR-OPS-03), oldest first."""

    async def run() -> int:
        settings = _settings(Path("config/models.yaml"), None, store_url, events_url, state_dir)
        async with AppContext(settings) as ctx:
            found = [
                a for a in alerts_in(await ctx.events.read(ALERT_STREAM)) if kind in (None, a.kind)
            ]
            if as_json:
                emit_json([{**asdict(a), "kind": str(a.kind)} for a in found])
                return EXIT_SUCCESS
            emit_table(
                ["raised", "kind", "subject", "detail"],
                [(a.ts, a.kind, a.subject, dict(a.detail)) for a in found],
            )
            return EXIT_SUCCESS

    run_coro(run())


@service_app.command("metrics")
def metrics(
    batch_id: str = typer.Option(..., "--batch-id"),
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """Trials per hour and sandbox start-latency percentiles of a batch (NFR-04/06)."""

    async def run() -> int:
        settings = _settings(Path("config/models.yaml"), None, store_url, events_url, state_dir)
        async with AppContext(settings) as ctx:
            result = batch_metrics(batch_id, await ctx.events.read(batch_id))
            if as_json:
                emit_json(asdict(result))
                return EXIT_SUCCESS
            rate = "-" if result.trials_per_hour is None else f"{result.trials_per_hour:.1f}"
            typer.echo(
                f"batch {batch_id}: {result.trials_finished} trial(s) finished "
                f"({result.trials_scored} scored) in {result.span_s:.0f} s, {rate} trials/hour"
            )
            emit_table(
                ["sandbox", "count", "p50 s", "p95 s", "max s"],
                [
                    (key, p.count, f"{p.p50:.2f}", f"{p.p95:.2f}", f"{p.max:.2f}")
                    for key, p in result.start_latency_s.items()
                ],
            )
            return EXIT_SUCCESS

    run_coro(run())
