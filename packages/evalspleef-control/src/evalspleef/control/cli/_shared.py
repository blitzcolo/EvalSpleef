"""Shared plumbing of the spleef CLI commands: settings builders, output helpers, exit mapping.

Every command module (``config``, ``models``, ``batch``, ``judges``, ...) takes its common
options, settings builders and table/JSON output from here; none of them imports the root
app module.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

import typer

from evalspleef.control.config import ConfigError
from evalspleef.core.batch import BatchGuardFailed
from evalspleef.spi.errors import SpleefError

from .context import AppContext, Settings, ensure_resolved
from .errors import EXIT_DOMAIN, EXIT_USAGE, CliError

__all__ = [
    "BATCH_OPT",
    "EVENTS_OPT",
    "INCLUDE_OPT",
    "JSON_OPT",
    "MODELS_OPT",
    "PROVIDERS_OPT",
    "STATE_OPT",
    "STORE_OPT",
    "TASKS_OPT",
    "TEMPLATES_OPT",
    "check_account_urls",
    "cli_settings",
    "emit_json",
    "emit_table",
    "run_coro",
    "store_settings",
]

MODELS_OPT = typer.Option(Path("config/models.yaml"), "--models", help="models.yaml path")
PROVIDERS_OPT = typer.Option(
    Path("config/providers.yaml"), "--providers", help="providers.yaml path"
)
BATCH_OPT = typer.Option(Path("config/batch.yaml"), "--batch", help="batch.yaml path")
TEMPLATES_OPT = typer.Option(
    None,
    "--templates-registry",
    help="template registry JSON (default: <tasks-dir>/../templates/registry.json)",
)

EVENTS_OPT = typer.Option(None, "--events-url", envvar="SPLEEF_EVENTS_URL", help="event store URL")
STORE_OPT = typer.Option(None, "--store-url", envvar="SPLEEF_STORE_URL", help="result store URL")
STATE_OPT = typer.Option(
    None, "--state-dir", envvar="SPLEEF_STATE_DIR", help="state directory (freeze records)"
)
TASKS_OPT = typer.Option(Path("tasks"), "--tasks-dir", help="task packs root directory")
JSON_OPT = typer.Option(False, "--json", help="print machine-readable JSON")
INCLUDE_OPT = typer.Option([], "--include", help="glob, default: every pack")


def cli_settings(
    models: Path,
    providers: Path | None,
    batch: Path | None,
    tasks_dir: Path,
    templates_registry: Path | None,
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
) -> Settings:
    return Settings.from_options(
        models=models,
        providers=providers,
        batch=batch,
        tasks_dir=tasks_dir,
        templates_registry=templates_registry,
        store_url=store_url,
        events_url=events_url,
        state_dir=state_dir,
    )


def check_account_urls(ctx: AppContext) -> None:
    """Model accounts must not carry unresolved environment placeholders."""
    config = ctx.providers_config()
    for name, account in sorted(config.model_accounts.items()):
        ensure_resolved(account.base_url, f"model account {name!r} base_url")
        ensure_resolved(
            config.gateway.internal_url if config.gateway else None,
            "providers.yaml gateway.internal_url",
        )


def store_settings(
    store_url: str | None,
    events_url: str | None,
    state_dir: Path | None,
    providers: Path | None = None,
) -> Settings:
    """Settings for store commands; ``providers`` only where a command resolves accounts."""
    return Settings.from_options(
        models=Path("config/models.yaml"),
        providers=providers,
        batch=None,
        tasks_dir=Path("tasks"),
        templates_registry=None,
        store_url=store_url,
        events_url=events_url,
        state_dir=state_dir,
    )


def emit_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
    text = [[str(cell) for cell in row] for row in rows]
    widths = [len(str(header)) for header in headers]
    for row in text:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    line = "  ".join(str(header).ljust(widths[index]) for index, header in enumerate(headers))
    typer.echo(line)
    typer.echo("  ".join("-" * width for width in widths))
    for row in text:
        typer.echo("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)))


def emit_json(data: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> None:
    typer.echo(json.dumps(data, indent=2, sort_keys=True, default=str))


def run_coro(coro: Coroutine[Any, Any, int]) -> None:
    """Run a command coroutine and map failures to the CLI exit codes."""
    try:
        code = asyncio.run(coro)
    except CliError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(exc.exit_code) from None
    except ConfigError as exc:
        typer.secho(f"configuration error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_USAGE) from None
    except BatchGuardFailed as exc:
        typer.secho(f"batch guard failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_DOMAIN) from None
    except SpleefError as exc:
        typer.secho(f"error: {exc.message}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_DOMAIN) from None
    raise typer.Exit(code)
