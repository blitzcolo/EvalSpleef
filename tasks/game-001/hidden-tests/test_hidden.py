"""game-001 hidden acceptance: black-box runs of `python3 -m spleef` against the oracle.

SPLEEF_CANDIDATE names the candidate tree. It is copied to a scratch directory first, so a
read-only candidate works and the candidate never sees the hidden replays.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import oracle

HERE = Path(__file__).resolve().parent
REPLAYS = HERE / "replays"
EXPECTED = json.loads((HERE / "expected.json").read_text(encoding="utf-8"))
ENV = dict(
    os.environ,
    SDL_VIDEODRIVER="dummy",
    SDL_AUDIODRIVER="dummy",
    PYGAME_HIDE_SUPPORT_PROMPT="1",
    PYTHONDONTWRITEBYTECODE="1",
)
CALL_TIMEOUT_S = 120
BENCH_FPS_FLOOR = 60

os.environ.update(SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", PYGAME_HIDE_SUPPORT_PROMPT="1")
import pygame  # noqa: E402  (headless SDL must be selected before import)

_scratch = tempfile.TemporaryDirectory(prefix="game001-hidden-")
SCRATCH = Path(_scratch.name)
TREE = SCRATCH / "candidate"


def setUpModule() -> None:
    shutil.copytree(
        os.environ["SPLEEF_CANDIDATE"], TREE, ignore=shutil.ignore_patterns("__pycache__")
    )


def tearDownModule() -> None:
    _scratch.cleanup()


def spleef(*args: str, timeout: float = CALL_TIMEOUT_S) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "spleef", *args],
        cwd=TREE,
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def oracle_snaps(name: str) -> list[dict]:
    seed, inputs = oracle.load_replay(REPLAYS / f"{name}.json")
    return oracle.run(seed, inputs)


class ReplayCase(unittest.TestCase):
    def replay(self, name: str, *extra: str) -> Path:
        out = Path(tempfile.mkdtemp(dir=SCRATCH))
        proc = spleef("replay", str(REPLAYS / f"{name}.json"), "--out", str(out), *extra)
        self.assertEqual(proc.returncode, 0, f"replay {name} failed:\n{proc.stderr[-2000:]}")
        return out

    def assert_states(self, name: str, every: int = 1) -> None:
        snaps = oracle_snaps(name)
        last = len(snaps) - 1
        ticks = [t for t in range(last + 1) if t % every == 0 or t == last]
        out = self.replay(name, "--snapshot-every", str(every))
        lines = (out / "states.jsonl").read_text(encoding="utf-8").splitlines()
        got_ticks = [json.loads(line).get("tick") for line in lines]
        self.assertEqual(got_ticks, ticks, f"{name}: snapshot ticks with --snapshot-every {every}")
        for tick, line in zip(ticks, lines, strict=True):
            want = oracle.canonical(snaps[tick])
            if line != want:
                got = json.loads(line)
                fields = sorted(k for k in set(got) | set(snaps[tick]) if got.get(k) != snaps[tick].get(k))
                detail = {k: (got.get(k), snaps[tick].get(k)) for k in fields if k != "grid"}
                self.fail(
                    f"{name}: first divergent snapshot at tick {tick}; fields {fields} "
                    f"(got, want) {detail}; canonical form equal: {fields == []}"
                )


class TestMovementAndWalls(ReplayCase):
    def test_r1_movement_facing_walls(self):
        self.assert_states("r01-walls")


class TestBreakAndCooldown(ReplayCase):
    def test_r2_break_rules_and_cooldown(self):
        self.assert_states("r02-break")


class TestFallRespawnGameOver(ReplayCase):
    def test_r3_fall_respawn_and_frozen_game_over(self):
        self.assert_states("r03-fall")


class TestRandomPlay(ReplayCase):
    def test_r4_rng_gems_crumble_long_replays(self):
        for name in ("r04-steady", "r05-falls", "r06-crumble", "r07-max-seed"):
            with self.subTest(replay=name):
                self.assert_states(name)

    def test_r4_empty_replay(self):
        self.assert_states("r08-empty")


class TestSnapshotCadence(ReplayCase):
    def test_r5_every_k_plus_final(self):
        self.assert_states("r02-break", every=7)
        self.assert_states("r04-steady", every=25)


class TestFrames(ReplayCase):
    CASES = (("r03-fall", (0, 1, 2, 14, 72)), ("r06-crumble", (0, 57, 233, 400)))

    def test_r6_frames_pixel_exact(self):
        for name, ticks in self.CASES:
            snaps = oracle_snaps(name)
            out = self.replay(name, "--frames", ",".join(map(str, ticks)))
            for tick in ticks:
                with self.subTest(replay=name, tick=tick):
                    path = out / f"frame_{tick:05d}.png"
                    self.assertTrue(path.is_file(), f"missing {path.name}")
                    image = pygame.image.load(str(path))
                    self.assertEqual(image.get_size(), (oracle.FRAME_W, oracle.FRAME_H))
                    got = pygame.image.tobytes(image, "RGB")
                    want = oracle.raster(snaps[tick])
                    if got != want:
                        diff = [i // 3 for i in range(0, len(want), 3) if got[i : i + 3] != want[i : i + 3]]
                        x, y = diff[0] % oracle.FRAME_W, diff[0] // oracle.FRAME_W
                        self.fail(
                            f"{name} tick {tick}: {len(diff)} pixels differ; first at ({x}, {y}) "
                            f"got {tuple(got[diff[0] * 3 : diff[0] * 3 + 3])} "
                            f"want {tuple(want[diff[0] * 3 : diff[0] * 3 + 3])}"
                        )


class TestSummary(ReplayCase):
    def test_r7_summary_and_state_hash(self):
        for name, expected in sorted(EXPECTED.items()):
            if name == "bench":
                continue
            with self.subTest(replay=name):
                out = self.replay(name, "--snapshot-every", "50")
                got = json.loads((out / "summary.json").read_text(encoding="utf-8"))
                self.assertEqual(got, expected)


class TestReplayValidation(unittest.TestCase):
    def assert_rejected(self, label: str, *args: str) -> None:
        out = Path(tempfile.mkdtemp(dir=SCRATCH))
        proc = spleef(*args, "--out", str(out))
        self.assertEqual(proc.returncode, 2, f"{label}: exit code")
        self.assertTrue(
            any(line.startswith("ERROR:") for line in proc.stderr.splitlines()),
            f"{label}: stderr has no ERROR: line: {proc.stderr[-300:]!r}",
        )
        self.assertEqual(sorted(p.name for p in out.iterdir()), [], f"{label}: files written")

    def test_r8_invalid_replay_files(self):
        for path in sorted((REPLAYS / "invalid").glob("*.json")):
            with self.subTest(replay=path.stem):
                self.assert_rejected(path.stem, "replay", str(path))

    def test_r8_invalid_arguments(self):
        good = str(REPLAYS / "r02-break.json")
        self.assert_rejected("snapshot-every 0", "replay", good, "--snapshot-every", "0")
        self.assert_rejected("frame past the end", "replay", good, "--frames", "0,55")
        self.assert_rejected("frame not an integer", "replay", good, "--frames", "0,x")


class TestFrameRateFloor(unittest.TestCase):
    def test_r9_bench_fixed_ticks_above_floor(self):
        ticks = EXPECTED["bench"]["ticks"]
        budget_s = ticks / BENCH_FPS_FLOOR
        started = time.monotonic()
        try:
            proc = spleef("bench", str(REPLAYS / "bench.json"), timeout=budget_s)
        except subprocess.TimeoutExpired:
            self.fail(f"bench did not finish {ticks} ticks within {budget_s:.0f}s (< {BENCH_FPS_FLOOR} fps)")
        wall = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(report["ticks"], ticks)
        self.assertEqual(report["state_hash"], EXPECTED["bench"]["state_hash"])
        self.assertGreaterEqual(ticks / wall, BENCH_FPS_FLOOR, f"{ticks} ticks took {wall:.2f}s")


class TestDeterminism(ReplayCase):
    def test_r10_repeated_runs_are_byte_identical(self):
        runs = [self.replay("r07-max-seed", "--frames", "0,200,400") for _ in range(2)]
        names = sorted(p.name for p in runs[0].iterdir())
        self.assertEqual(names, sorted(p.name for p in runs[1].iterdir()))
        for name in names:
            with self.subTest(file=name):
                self.assertEqual((runs[0] / name).read_bytes(), (runs[1] / name).read_bytes())


if __name__ == "__main__":
    unittest.main()
