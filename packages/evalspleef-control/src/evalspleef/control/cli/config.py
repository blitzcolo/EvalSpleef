"""``spleef config validate``: load models.yaml, providers.yaml and batch.yaml and check their
cross-references (accounts, judges, runner shells, task packs).
"""

from __future__ import annotations

import os
from pathlib import Path

import typer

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
    cli_settings,
    emit_json,
    run_coro,
)
from .context import (
    AppContext,
    load_models_config,
)
from .errors import EXIT_SUCCESS, EXIT_USAGE

__all__ = ["config_app"]

config_app = typer.Typer(no_args_is_help=True)


@config_app.command("validate")
def config_validate(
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
    """Validate models.yaml, providers.yaml and batch.yaml plus their cross-references."""
    run_coro(
        _config_validate(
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


async def _config_validate(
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
        models,
        providers,
        batch,
        tasks_dir,
        templates_registry,
        store_url,
        events_url,
        state_dir,
    )
    async with AppContext(settings) as ctx:
        specs = load_models_config(models, os.environ)
        providers_config = ctx.providers_config()
        batch_config = ctx.load_batch_config()
        # Instantiating the registry proves every referenced adapter is installed.
        registry = ctx.provider_registry()

        slugs = [spec.slug for spec in specs]
        problems: list[str] = []
        for slug in sorted({slug for slug in slugs if slugs.count(slug) > 1}):
            problems.append(f"models.yaml: duplicate slug {slug!r}")
        spec_by_slug = {spec.slug: spec for spec in specs}
        for spec in specs:
            if spec.deployment.account not in providers_config.model_accounts:
                problems.append(
                    f"models.yaml: {spec.slug}: unknown model account "
                    f"{spec.deployment.account!r} (providers.yaml model_accounts)"
                )
        for slug in batch_config.models:
            if slug not in spec_by_slug:
                problems.append(f"batch.yaml: unknown model {slug!r} (not in models.yaml)")
        for slug in batch_config.judges:
            if slug not in spec_by_slug:
                problems.append(f"batch.yaml: unknown judge {slug!r} (not in models.yaml)")
        runner_slugs = set(registry.runner_classes())
        shells = {batch_config.shells.unified, *batch_config.shells.native.values()} - {None}
        for shell in sorted(str(shell) for shell in shells):
            if shell not in runner_slugs:
                problems.append(
                    f"batch.yaml: no agent runner installed for shell {shell!r} "
                    f"(available: {sorted(runner_slugs)})"
                )
        packs = ctx.discover_task_packs(batch_config)
        if as_json:
            emit_json(
                {
                    "ok": not problems,
                    "problems": problems,
                    "models": slugs,
                    "sandbox_instances": sorted(providers_config.sandbox_instances),
                    "model_accounts": sorted(providers_config.model_accounts),
                    "runners": sorted(runner_slugs),
                    "tasks": [pack.task_id for pack in packs],
                    "batch": batch_config.batch,
                }
            )
        else:
            for problem in problems:
                typer.secho(f"invalid: {problem}", fg=typer.colors.RED, err=True)
            typer.echo(f"models:    {len(specs)} ({', '.join(slugs)})")
            typer.echo(
                f"providers: {len(providers_config.sandbox_instances)} sandbox instance(s), "
                f"{len(providers_config.model_accounts)} model account(s)"
            )
            typer.echo(f"runners:   {', '.join(sorted(runner_slugs))}")
            typer.echo(f"tasks:     {len(packs)} pack(s): {', '.join(p.task_id for p in packs)}")
            typer.echo(f"batch:     {batch_config.batch} ({batch_config.epochs} epoch(s))")
            typer.echo("config ok" if not problems else "config invalid")
        return EXIT_SUCCESS if not problems else EXIT_USAGE
