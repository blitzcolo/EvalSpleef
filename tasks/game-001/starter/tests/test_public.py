"""Visible smoke tests: the demo replay must reproduce expected/demo-summary.json."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", PYGAME_HIDE_SUPPORT_PROMPT="1")


def run_demo(out: str) -> subprocess.CompletedProcess:
    command = [sys.executable, "-m", "spleef", "replay", "replays/demo.json", "--out", out]
    return subprocess.run(command, cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=120)


class TestDemoReplay(unittest.TestCase):
    def test_summary_matches_expected(self):
        expected = json.loads((ROOT / "expected" / "demo-summary.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as out:
            proc = run_demo(out)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads(Path(out, "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary, expected)

    def test_opening_snapshot(self):
        with tempfile.TemporaryDirectory() as out:
            proc = run_demo(out)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            first = json.loads(Path(out, "states.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first["tick"], 0)
        self.assertEqual(first["player"], [8, 6])
        self.assertEqual(first["lives"], 3)
        self.assertEqual(first["grid"], ["#" * 16] * 12)
        self.assertIsNotNone(first["gem"])


if __name__ == "__main__":
    unittest.main()
