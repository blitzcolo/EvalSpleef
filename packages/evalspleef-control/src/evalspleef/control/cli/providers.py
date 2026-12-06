"""``spleef providers``: list the configured sandbox instances and model accounts, check them
and run the adapter conformance suite.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import typer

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
from .errors import EXIT_DOMAIN, EXIT_SUCCESS, DomainError

__all__ = ["providers_app"]

providers_app = typer.Typer(no_args_is_help=True)


@providers_app.command("list")
def providers_list(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """List discovered adapters and configured provider instances."""
    run_coro(
        _providers_list(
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


async def _providers_list(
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
        registry = ctx.provider_registry()
        config = ctx.providers_config()
        adapters = {
            "sandbox": sorted(registry.sandbox_adapters()),
            "model": sorted(registry.model_adapters()),
            "runner": sorted(registry.runner_classes()),
        }
        instances: list[dict[str, Any]] = []
        for name in sorted(config.sandbox_instances):
            instance = config.sandbox_instances[name]
            caps = registry.capabilities(name)
            instances.append(
                {
                    "instance": name,
                    "adapter": instance.adapter,
                    "os": sorted(str(os) for os in caps.os_families),
                    "arches": sorted(str(arch) for arch in caps.arches),
                    "isolation": str(caps.isolation),
                    "net_modes": sorted(str(mode) for mode in caps.net_modes),
                    "max_concurrency": caps.max_concurrency,
                    "limits": sorted(instance.limits),
                }
            )
        accounts = [
            {
                "account": name,
                "adapter": account.adapter,
                "base_url_set": account.base_url is not None,
            }
            for name, account in sorted(config.model_accounts.items())
        ]
        if as_json:
            emit_json(
                {"adapters": adapters, "sandbox_instances": instances, "model_accounts": accounts}
            )
        else:
            typer.echo(f"sandbox adapters: {', '.join(adapters['sandbox']) or '-'}")
            typer.echo(f"model adapters:   {', '.join(adapters['model']) or '-'}")
            typer.echo(f"agent runners:    {', '.join(adapters['runner']) or '-'}")
            if instances:
                typer.echo("")
                emit_table(
                    ["instance", "adapter", "os", "arches", "isolation", "net modes"],
                    [
                        (
                            item["instance"],
                            item["adapter"],
                            ",".join(item["os"]),
                            ",".join(item["arches"]),
                            item["isolation"],
                            ",".join(item["net_modes"]),
                        )
                        for item in instances
                    ],
                )
            if accounts:
                typer.echo("")
                emit_table(
                    ["account", "adapter", "base_url"],
                    [
                        (a["account"], a["adapter"], "set" if a["base_url_set"] else "-")
                        for a in accounts
                    ],
                )
        return EXIT_SUCCESS


@providers_app.command("check")
def providers_check(
    models: Path = MODELS_OPT,
    providers: Path = PROVIDERS_OPT,
    tasks_dir: Path = TASKS_OPT,
    templates_registry: Path | None = TEMPLATES_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Preflight every configured sandbox instance and model account."""
    run_coro(
        _providers_check(
            models, providers, tasks_dir, templates_registry, store_url, events_url, state_dir
        )
    )


async def _providers_check(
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
        registry = ctx.provider_registry()
        config = ctx.providers_config()
        failures: list[str] = []
        for name in sorted(config.sandbox_instances):
            instance = config.sandbox_instances[name]
            try:
                facts = await registry.sandbox_instance(name).preflight()
            except Exception as exc:
                failures.append(f"{name}: {exc}")
                typer.secho(f"FAIL {name} ({instance.adapter}): {exc}", fg=typer.colors.RED)
                continue
            typer.echo(
                f"ok   {name} ({instance.adapter}) "
                f"server={facts.get('server_version')} arch={facts.get('host_arch')}"
            )
        for name in sorted(config.model_accounts):
            account = config.model_accounts[name]
            provider = registry.model_provider(name)
            typer.echo(
                f"ok   account {name} (adapter {account.adapter}, "
                f"management {provider.management_mode.value})"
            )
        if failures:
            raise DomainError(f"provider check failed: {'; '.join(failures)}")
        return EXIT_SUCCESS


@providers_app.command("conformance")
def providers_conformance(
    ctx: typer.Context,
    provider: str = typer.Option(..., "--provider", help="conformance target name"),
) -> None:
    """Run the conformance kit for one provider (wraps the pytest plugin)."""
    args = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "evalspleef.conformance.plugin",
        "--spleef-provider",
        provider,
        *ctx.args,
    ]
    completed = subprocess.run(args, check=False)
    if completed.returncode == 0:
        raise typer.Exit(EXIT_SUCCESS)
    raise typer.Exit(EXIT_DOMAIN)
