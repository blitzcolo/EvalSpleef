"""The candidate tree a verifying-side pause keeps for a human resume, and its integrity check.

The evaluator verifies a sanitised tree under the trial's scratch directory, which teardown
removes. A pause copies it to ``<retain root>/<batch>/<trial>`` with the digest of every file,
so a resume can prove it verifies exactly the evidence the pause saw.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..batch.executor import PlannedTrial
from .types import EvaluationResult

__all__ = ["RetainedEvidence", "retain_evidence"]


@dataclass(frozen=True)
class RetainedEvidence:
    """The sanitised candidate tree of the paused verification and the digest of every file."""

    tree: Path
    files: Mapping[str, str]
    """Tree-relative POSIX path -> sha256 hex, taken when the tree was retained."""

    def changed(self) -> tuple[str, ...]:
        """Paths missing, added or rewritten since the tree was retained (blocking I/O)."""
        current = _digest_tree(self.tree) if self.tree.is_dir() else {}
        return tuple(
            sorted(
                path
                for path in {*self.files, *current}
                if self.files.get(path) != current.get(path)
            )
        )

    def discard(self) -> None:
        """Remove the retained tree once the trial no longer waits for a human (blocking I/O)."""
        shutil.rmtree(self.tree, ignore_errors=True)


async def retain_evidence(
    final: EvaluationResult, root: Path, trial: PlannedTrial
) -> RetainedEvidence | None:
    """Copy the tree ``final`` verified out of the scratch directory, which teardown removes."""
    if final.export_tree is None:
        return None
    target = root / trial.batch_id / trial.trial_id
    return await asyncio.to_thread(_retain, final.export_tree, target)


def _retain(source: Path, target: Path) -> RetainedEvidence:
    shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target)
    return RetainedEvidence(target, _digest_tree(target))


def _digest_tree(tree: Path) -> dict[str, str]:
    return {
        path.relative_to(tree).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(tree.rglob("*"))
        if path.is_file()
    }
