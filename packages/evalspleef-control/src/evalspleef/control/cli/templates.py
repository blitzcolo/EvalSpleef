"""``spleef templates build|check``: per-carrier templates and their fingerprints (TECH-DESIGN 7.6).

``build`` builds one environment on one carrier, measures the ``env-fingerprint`` inside
the result and records the build in the template registry under (environment, carrier).
``check`` compares every carrier's fingerprint of an environment with the baseline's.
``build --layer`` builds a shell layer (``<templates-dir>/shells/<layer>``) on the
environment's registered build for the carrier and records it as ``<env>+<layer>``.

Exit codes: 0 success, 1 a refused build or deviating fingerprints, 2 a usage error.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
import yaml

from evalspleef.control.config import ProvidersFileConfig
from evalspleef.control.providers import ProviderRegistry
from evalspleef.control.templates import (
    BuildTarget,
    CarrierBuild,
    TemplateCatalog,
    build_on_carrier,
    describe_comparison,
)
from evalspleef.spi.sandbox import SandboxProvider

from ._shared import JSON_OPT, emit_json, emit_table, run_coro
from .context import build_secret_resolver, load_providers_config
from .errors import EXIT_DOMAIN, EXIT_SUCCESS, EXIT_USAGE, UsageError

__all__ = ["templates_app"]

templates_app = typer.Typer(
    no_args_is_help=True, help="Build task environment templates per carrier and compare them."
)

_ENV_OPT = typer.Option(..., "--env", help="environment id: a directory under --templates-dir")
_CARRIER_OPT = typer.Option(
    ..., "--carrier", help="providers.yaml sandbox instance, or a sandbox adapter name"
)
_TAG_OPT = typer.Option(None, "--tag", help="template tag (default: env.yaml 'tag')")
_TEMPLATES_DIR_OPT = typer.Option(
    Path("templates"), "--templates-dir", help="environment definitions root"
)
_REGISTRY_OPT = typer.Option(
    None, "--templates-registry", help="registry JSON (default: <templates-dir>/registry.json)"
)
_PROVIDERS_OPT = typer.Option(
    Path("config/providers.yaml"), "--providers", help="providers.yaml (optional for adapters)"
)
_BUILT_AT_OPT = typer.Option(None, "--built-at", help="ISO 8601 build time (default: now)")
_NO_CACHE_OPT = typer.Option(
    False, "--no-cache", help="resolve base image and packages anew (for cross-carrier checks)"
)
_LAYER_OPT = typer.Option(
    None,
    "--layer",
    help="shell layer under <templates-dir>/shells, built on ENV's build for CARRIER "
    "and recorded as ENV+LAYER (for example claude-code)",
)
_BASE_ARG = re.compile(r"(?m)^ARG BASE_IMAGE[ \t]*$")


def _registry_path(templates_dir: Path, registry: Path | None) -> Path:
    return registry if registry is not None else templates_dir / "registry.json"


def _carrier(providers: Path, name: str) -> tuple[str, SandboxProvider]:
    """The carrier's registry key (its adapter name) and an untraced adapter instance.

    Builds are not trial traffic, and the build operation is adapter-specific, so the
    adapter is instantiated directly rather than through the traced instance wrapper.
    """
    config = (
        load_providers_config(providers, os.environ)
        if providers.is_file()
        else ProvidersFileConfig()
    )
    secrets = build_secret_resolver(os.environ)
    adapters = ProviderRegistry(config, secrets).sandbox_adapters()
    instance = config.sandbox_instances.get(name)
    adapter = instance.adapter if instance is not None else name
    if adapter not in adapters:
        raise UsageError(
            f"--carrier {name!r} is neither a sandbox instance in {providers} nor an installed "
            f"sandbox adapter ({', '.join(sorted(adapters))})"
        )
    settings: dict[str, Any] = dict(instance.config) if instance is not None else {}
    return adapter, adapters[adapter](instance=name, config=settings, secrets=secrets)


def _default_tag(context: Path, env_id: str) -> str:
    env_file = context / "env.yaml"
    meta = yaml.safe_load(env_file.read_text(encoding="utf-8")) if env_file.is_file() else None
    tag = meta.get("tag") if isinstance(meta, dict) else None
    return str(tag) if tag else f"llm-eval/{env_id}:local"


@templates_app.command("build")
def templates_build(
    env: str = _ENV_OPT,
    carrier: str = _CARRIER_OPT,
    tag: str | None = _TAG_OPT,
    templates_dir: Path = _TEMPLATES_DIR_OPT,
    registry: Path | None = _REGISTRY_OPT,
    providers: Path = _PROVIDERS_OPT,
    built_at: str | None = _BUILT_AT_OPT,
    no_cache: bool = _NO_CACHE_OPT,
    layer: str | None = _LAYER_OPT,
) -> None:
    """Build ENV (or its shell LAYER) on CARRIER, fingerprint it inside, record it."""
    context = templates_dir / env
    if not context.is_dir():
        typer.secho(f"error: no environment definition at {context}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_USAGE)
    layer_context = templates_dir / "shells" / layer if layer is not None else None
    if layer_context is not None and not (layer_context / "Dockerfile").is_file():
        typer.secho(f"error: no shell layer at {layer_context}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_USAGE)
    target = BuildTarget(
        env_id=env, context=context, tag=tag or _default_tag(context, env), no_cache=no_cache
    )
    run_coro(
        _build(
            target,
            carrier,
            _registry_path(templates_dir, registry),
            providers,
            built_at,
            layer_context,
            tag,
        )
    )


def _layer_target(
    target: BuildTarget, layer_context: Path, base: CarrierBuild, tag: str | None, staging: Path
) -> BuildTarget:
    """The layer's build context in ``staging``, its ``ARG BASE_IMAGE`` set to ``base``."""
    shutil.copytree(layer_context, staging, dirs_exist_ok=True)
    dockerfile = staging / "Dockerfile"
    pinned, count = _BASE_ARG.subn(f"ARG BASE_IMAGE={base.ref}", dockerfile.read_text("utf-8"))
    if count != 1:
        raise UsageError(
            f"{layer_context / 'Dockerfile'} must declare 'ARG BASE_IMAGE' once: the layer is "
            "built FROM the environment's registered build"
        )
    dockerfile.write_text(pinned, encoding="utf-8")
    return BuildTarget(
        env_id=f"{target.env_id}+{layer_context.name}",
        context=staging,
        tag=tag or f"{base.ref}-{layer_context.name}",
        no_cache=target.no_cache,
    )


async def _build(
    target: BuildTarget,
    carrier_name: str,
    registry: Path,
    providers: Path,
    built_at: str | None,
    layer_context: Path | None = None,
    layer_tag: str | None = None,
) -> int:
    catalog = TemplateCatalog.load(registry)
    key, carrier = _carrier(providers, carrier_name)
    base: CarrierBuild | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="spleef-layer-") as staging:
            if layer_context is not None:
                environment = catalog.environments.get(target.env_id)
                base = environment.builds.get(key) if environment is not None else None
                if base is None:
                    raise UsageError(
                        f"no {target.env_id} build for {key} in {registry}: build the "
                        f"environment first (spleef templates build --env {target.env_id} "
                        f"--carrier {carrier_name})"
                    )
                target = _layer_target(target, layer_context, base, layer_tag, Path(staging))
            build = await build_on_carrier(
                carrier, target, built_at=built_at or datetime.now(UTC).isoformat()
            )
    finally:
        close = getattr(carrier, "close", None)
        if close is not None:
            await close()
    if base is not None:
        build = replace(build, base_digest=base.digest)
    env_id = target.env_id
    catalog = catalog.with_build(env_id, key, build)
    catalog.save(registry)
    environment = catalog.environments[env_id]
    typer.echo(f"built {env_id} on {key}: {build.kind} {build.ref}@{build.digest}")
    typer.echo(f"fingerprint recorded in {registry} (baseline: {environment.baseline})")
    for problem in describe_comparison(environment.check()):
        typer.secho(f"warning: {problem}", fg=typer.colors.YELLOW, err=True)
    return EXIT_SUCCESS


@templates_app.command("check")
def templates_check(
    env: str = _ENV_OPT,
    templates_dir: Path = _TEMPLATES_DIR_OPT,
    registry: Path | None = _REGISTRY_OPT,
    as_json: bool = JSON_OPT,
) -> None:
    """Compare every carrier's fingerprint of ENV with the baseline's; exit 1 on a deviation."""
    run_coro(_check(env, _registry_path(templates_dir, registry), as_json))


async def _check(env_id: str, registry: Path, as_json: bool) -> int:
    environment = TemplateCatalog.load(registry).environments.get(env_id)
    if environment is None:
        raise UsageError(f"no builds of {env_id} in {registry}; run 'spleef templates build'")
    comparison = environment.check()
    deviations = {diff.provider: diff.unexpected for diff in comparison.diffs}
    if as_json:
        emit_json(
            {
                "env": env_id,
                "baseline": environment.baseline,
                "ok": comparison.ok,
                "differing": {carrier: list(fields) for carrier, fields in deviations.items()},
            }
        )
    else:
        rows = []
        for carrier, build in sorted(environment.builds.items()):
            if carrier == environment.baseline:
                status = "baseline"
            elif deviations[carrier]:
                status = "differs: " + ", ".join(deviations[carrier])
            else:
                status = "matches"
            rows.append((carrier, build.kind, f"{build.ref}@{build.digest}", status))
        emit_table(("carrier", "kind", "template", "fingerprint"), rows)
    problems = describe_comparison(comparison)
    for problem in problems:
        typer.secho(f"fingerprint mismatch: {problem}", fg=typer.colors.RED, err=True)
    return EXIT_DOMAIN if problems else EXIT_SUCCESS
