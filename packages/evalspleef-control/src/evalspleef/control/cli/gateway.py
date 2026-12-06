"""``spleef gateway serve``: hand over to the ``spleef-gateway`` console script."""

from __future__ import annotations

import os
import shutil

import typer

from .errors import EXIT_USAGE

__all__ = ["gateway_app"]

gateway_app = typer.Typer(no_args_is_help=True)


@gateway_app.command(
    "serve",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def gateway_serve(ctx: typer.Context) -> None:
    """Run the model gateway (delegates to the spleef-gateway console script)."""
    if shutil.which("spleef-gateway") is None:
        typer.secho(
            "error: the 'spleef-gateway' executable is not on PATH",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(EXIT_USAGE)
    os.execvpe("spleef-gateway", ["spleef-gateway", *ctx.args], os.environ)
