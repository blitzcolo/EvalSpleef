"""``spleef lint``: lint task packs against the pack contract (PRD appendix E.1).

A top-level command, registered on the root app by :mod:`evalspleef.control.cli.app`.
"""

from __future__ import annotations

import asyncio
import fnmatch
from collections.abc import Sequence
from pathlib import Path

import typer

from evalspleef.control.taskpack import lint_task_pack_dir

from ._shared import (
    EVENTS_OPT,
    INCLUDE_OPT,
    STATE_OPT,
    STORE_OPT,
    TASKS_OPT,
    run_coro,
)
from .errors import EXIT_SUCCESS, DomainError, UsageError

__all__ = ["tasks_lint"]


def tasks_lint(
    tasks_dir: Path = TASKS_OPT,
    include: list[str] = INCLUDE_OPT,
    store_url: str | None = STORE_OPT,
    events_url: str | None = EVENTS_OPT,
    state_dir: Path | None = STATE_OPT,
) -> None:
    """Lint task packs against the pack contract (PRD appendix E.1)."""
    del store_url, events_url, state_dir  # linting needs no stores
    run_coro(_tasks_lint(tasks_dir, include))


async def _tasks_lint(tasks_dir: Path, include: Sequence[str]) -> int:
    failed = await asyncio.to_thread(_lint_packs_on_disk, tasks_dir, include)
    if failed:
        raise DomainError("task pack lint failed")
    return EXIT_SUCCESS


def _lint_packs_on_disk(tasks_dir: Path, include: Sequence[str]) -> bool:
    """Lint every matching pack directory; True when at least one pack has errors."""
    if not tasks_dir.is_dir():
        raise UsageError(f"tasks directory not found: {tasks_dir}")
    patterns = list(include) or ["*"]
    failed = False
    for child in sorted(tasks_dir.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if not any(fnmatch.fnmatchcase(child.name, pattern) for pattern in patterns):
            continue
        report = lint_task_pack_dir(child)
        if report.ok:
            typer.echo(f"ok   {report.task_id}")
        else:
            failed = True
            for issue in report.issues:
                color = typer.colors.RED if issue.severity == "error" else typer.colors.YELLOW
                typer.secho(f"{issue.severity}  {report.task_id}: {issue}", fg=color, err=True)
    return failed
