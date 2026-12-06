"""``spleef hosts``: list registered sandbox hosts and drain one."""

from __future__ import annotations

import time
from pathlib import Path

import typer

from evalspleef.control.store.hosts import HostInventory, HostMoveRefused

from ._shared import (
    EVENTS_OPT,
    JSON_OPT,
    MODELS_OPT,
    PROVIDERS_OPT,
    STATE_OPT,
    STORE_OPT,
    TASKS_OPT,
    TEMPLATES_OPT,
    cli_settings,
    emit_json,
    emit_table,
    run_coro,
)
from .context import (
    AppContext,
)
from .errors import EXIT_SUCCESS, DomainError

__all__ = ["hosts_app"]

hosts_app = typer.Typer(no_args_is_help=True)


@hosts_app.command("list")
def hosts_list(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """List hosts registered by hostd agents, from any process (the persisted registry)."""
    run_coro(
        _hosts_list(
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


async def _hosts_list(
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
        rows = await ctx.hosts.list_all()
        if as_json:
            emit_json(
                [
                    {
                        "host_id": row.host_id,
                        "instance": row.instance,
                        "state": row.state,
                        "last_heartbeat": row.last_heartbeat,
                        "registered_at": row.registered_at,
                        "hostd_version": row.hostd_version,
                        "providers": row.info.get("providers", []),
                    }
                    for row in rows
                ]
            )
        else:
            if not rows:
                typer.echo("no hosts registered (hostd agents register with a batch run)")
            emit_table(
                ["host", "instance", "state", "providers", "registered", "last heartbeat"],
                [
                    (
                        row.host_id,
                        row.instance or "-",
                        row.state,
                        ",".join(row.providers) or "-",
                        row.registered_at or "-",
                        row.last_heartbeat or "-",
                    )
                    for row in rows
                ],
            )
        return EXIT_SUCCESS


@hosts_app.command("drain")
def hosts_drain(
    host_id: str = typer.Option(..., "--host-id"),
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Mark a host draining: its trials finish, new leases go elsewhere."""
    run_coro(
        _hosts_drain(
            host_id,
            models,
            providers,
            tasks_dir,
            templates_registry,
            store_url,
            events_url,
            state_dir,
        )
    )


async def _hosts_drain(
    host_id: str,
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
        inventory = HostInventory(ctx.hosts, ctx.events, now=time.time, actor="operator")
        try:
            await inventory.drain(host_id)
        except HostMoveRefused as exc:
            raise DomainError(str(exc)) from exc
        typer.echo(f"{host_id}  active -> draining")
        return EXIT_SUCCESS
