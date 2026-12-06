"""The spleef CLI (PRD FR-OPS-01): the root app that mounts every command group.

Commands: ``config validate``; ``models register|attach|probe|bench|warm|retire|list|tickets``;
``providers list|check|conformance``; ``hosts list|drain``; ``lint``;
``batch plan|freeze|run|costs|report``; ``trials``; ``gateway serve``; ``presets``; ``judges``;
``templates``; ``service``. Each group lives in its own module.

Output is plain text tables; ``--json`` switches the list/report commands to JSON.
Exit codes: 0 success, 1 domain failure, 2 usage or configuration error. Secrets
(SecretRef values and resolved credentials) are never printed.
"""

from __future__ import annotations

import typer

from .batch import batch_app
from .config import config_app
from .gateway import gateway_app
from .hosts import hosts_app
from .judges import judges_app
from .lint import tasks_lint
from .models import models_app
from .presets import presets_app
from .providers import providers_app
from .service import service_app
from .templates import templates_app
from .trials import trials_app

__all__ = ["app", "main"]

app = typer.Typer(
    name="spleef",
    help="EvalSpleef control plane CLI (PRD FR-OPS-01).",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(config_app, name="config")
app.add_typer(models_app, name="models")
app.add_typer(providers_app, name="providers")
app.add_typer(hosts_app, name="hosts")
app.add_typer(batch_app, name="batch")
app.add_typer(trials_app, name="trials")
app.add_typer(gateway_app, name="gateway")
app.add_typer(presets_app, name="presets")
app.add_typer(judges_app, name="judges")
app.add_typer(templates_app, name="templates")
app.add_typer(service_app, name="service")
app.command("lint")(tasks_lint)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
