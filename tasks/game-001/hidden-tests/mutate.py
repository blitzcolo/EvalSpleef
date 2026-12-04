#!/usr/bin/env python3
"""game-001 mutation check: every single-point mutant of reference A must fail the hidden suite.

    python3 hidden-tests/mutate.py <tree with reference-a.patch applied>

Exit 0 when every mutant is killed, 1 when one survives, 2 when a mutation site is missing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

MUTANTS = [
    ("M1-crumble-period", "spleef/game.py", "CRUMBLE_PERIOD = 8", "CRUMBLE_PERIOD = 7"),
    ("M2-break-cooldown", "spleef/game.py", "BREAK_COOLDOWN = 4", "BREAK_COOLDOWN = 3"),
    (
        "M3-respawn-keeps-facing",
        "spleef/game.py",
        '                self.player = SPAWN\n                self.facing = "U"\n',
        "                self.player = SPAWN\n",
    ),
    (
        "M4-crumble-under-gem",
        "spleef/game.py",
        "excluded=(self.player, SPAWN, self.gem)",
        "excluded=(self.player, SPAWN)",
    ),
    (
        "M5-player-drawn-after-game-over",
        "spleef/game.py",
        "    if not state.game_over:\n        left, top = cell_origin(*state.player)",
        "    if True:\n        left, top = cell_origin(*state.player)",
    ),
    ("M6-floor-colour", "spleef/game.py", "FLOOR_COLOR = (198, 198, 186)", "FLOOR_COLOR = (198, 198, 187)"),
    ("M7-survival-period", "spleef/game.py", "SURVIVAL_PERIOD = 30", "SURVIVAL_PERIOD = 25"),
    (
        "M8-bench-throttled",
        "spleef/app.py",
        "        state = game.step(state, key)\n        game.render(state, surface)\n",
        "        state = game.step(state, key)\n        game.render(state, surface)\n"
        "        time.sleep(0.02)\n",
    ),
    (
        "M9-final-snapshot-dropped",
        "spleef/app.py",
        "if tick % args.snapshot_every == 0 or tick == last:",
        "if tick % args.snapshot_every == 0:",
    ),
    ("M10-bool-seed-accepted", "spleef/app.py", "isinstance(seed, bool) or ", ""),
]


def suite_passes(tree: Path) -> bool:
    env = dict(os.environ, SPLEEF_CANDIDATE=str(tree), PYTHONDONTWRITEBYTECODE="1")
    command = [sys.executable, "-m", "unittest", "discover", "-f", "-s", str(HERE), "-p", "test_hidden.py"]
    return subprocess.run(command, env=env, capture_output=True, timeout=600).returncode == 0


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: mutate.py <fixed tree>", file=sys.stderr)
        return 2
    fixed = Path(argv[1])
    survivors = []
    with tempfile.TemporaryDirectory(prefix="game001-mutants-") as scratch:
        for name, rel, before, after in MUTANTS:
            source = (fixed / rel).read_text(encoding="utf-8")
            if source.count(before) != 1:
                print(f"ERROR: {name}: mutation site not found exactly once in {rel}", file=sys.stderr)
                return 2
            tree = Path(scratch) / name
            shutil.copytree(fixed, tree, ignore=shutil.ignore_patterns("__pycache__"))
            (tree / rel).write_text(source.replace(before, after), encoding="utf-8")
            killed = not suite_passes(tree)
            print(f"  {name}: {'killed' if killed else 'SURVIVED'}")
            if not killed:
                survivors.append(name)
    print(f"mutants killed: {len(MUTANTS) - len(survivors)}/{len(MUTANTS)}")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
