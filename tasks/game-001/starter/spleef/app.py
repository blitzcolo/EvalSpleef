"""Command line: replay (snapshots, frames, summary), bench and interactive play."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import pygame

from spleef import game

REPLAY_FORMAT = "spleef-replay/1"
KEYS = frozenset(".UDLRB")
SEED_LIMIT = 2**31
TICKS_PER_SECOND = 10


class UsageError(Exception):
    """Invalid replay file or argument; reported as one ERROR: line and exit code 2."""


def load_replay(path: str) -> tuple[int, str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UsageError(f"cannot read replay {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise UsageError("replay must be a JSON object")
    if data.get("format") != REPLAY_FORMAT:
        raise UsageError(f"replay format must be {REPLAY_FORMAT!r}")
    seed = data.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < SEED_LIMIT:
        raise UsageError("seed must be an integer in [0, 2^31)")
    inputs = data.get("inputs")
    if not isinstance(inputs, str) or not set(inputs) <= KEYS:
        raise UsageError("inputs must be a string of . U D L R B")
    return seed, inputs


def canonical(snapshot: dict) -> str:
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":"))


def state_hash(snapshot: dict) -> str:
    return hashlib.sha256(canonical(snapshot).encode("utf-8")).hexdigest()


def parse_frames(text: str | None, ticks: int) -> set[int]:
    if not text:
        return set()
    try:
        frames = {int(part) for part in text.split(",")}
    except ValueError as exc:
        raise UsageError(f"--frames must be comma-separated integers: {text!r}") from exc
    outside = sorted(t for t in frames if not 0 <= t <= ticks)
    if outside:
        raise UsageError(f"frame ticks outside 0..{ticks}: {outside}")
    return frames


def advance(state, key: str, surface: pygame.Surface, clock: pygame.time.Clock):
    """Run one tick, draw it and keep the game at TICKS_PER_SECOND."""
    state = game.step(state, key)
    game.render(state, surface)
    clock.tick(TICKS_PER_SECOND)
    return state


def cmd_replay(args: argparse.Namespace) -> int:
    seed, inputs = load_replay(args.replay)
    if args.snapshot_every < 1:
        raise UsageError("--snapshot-every must be >= 1")
    frames = parse_frames(args.frames, len(inputs))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    surface = pygame.Surface((game.WIDTH, game.HEIGHT))
    last = len(inputs)
    lines: list[str] = []

    def record(tick: int, state) -> dict:
        snapshot = game.snapshot(state)
        if tick % args.snapshot_every == 0 or tick == last:
            lines.append(canonical(snapshot))
        if tick in frames:
            game.render(state, surface)
            pygame.image.save(surface, str(out / f"frame_{tick:05d}.png"))
        return snapshot

    state = game.new_game(seed)
    final = record(0, state)
    for tick, key in enumerate(inputs, start=1):
        state = game.step(state, key)
        final = record(tick, state)

    (out / "states.jsonl").write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    summary = {
        "ticks": final["tick"],
        "score": final["score"],
        "lives": final["lives"],
        "game_over": final["game_over"],
        "state_hash": state_hash(final),
    }
    (out / "summary.json").write_text(json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    seed, inputs = load_replay(args.replay)
    surface = pygame.Surface((game.WIDTH, game.HEIGHT))
    clock = pygame.time.Clock()
    state = game.new_game(seed)
    started = time.perf_counter()
    for key in inputs:
        state = advance(state, key, surface, clock)
    elapsed = time.perf_counter() - started
    fps = len(inputs) / elapsed if elapsed > 0 else float("inf")
    result = {
        "ticks": len(inputs),
        "state_hash": state_hash(game.snapshot(state)),
        "elapsed_s": round(elapsed, 4),
        "fps": round(fps, 1),
    }
    print(json.dumps(result, sort_keys=True))
    return 0


PLAY_KEYS = {
    pygame.K_UP: "U",
    pygame.K_DOWN: "D",
    pygame.K_LEFT: "L",
    pygame.K_RIGHT: "R",
    pygame.K_SPACE: "B",
}


def cmd_play(args: argparse.Namespace) -> int:
    if not 0 <= args.seed < SEED_LIMIT:
        raise UsageError("seed must be an integer in [0, 2^31)")
    pygame.init()
    try:
        screen = pygame.display.set_mode((game.WIDTH, game.HEIGHT))
        pygame.display.set_caption("Spleef")
        clock = pygame.time.Clock()
        state = game.new_game(args.seed)
        running = True
        while running:
            key = "."
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.KEYDOWN:
                    key = PLAY_KEYS.get(event.key, key)
            state = advance(state, key, screen, clock)
            pygame.display.flip()
    finally:
        pygame.quit()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spleef")
    sub = parser.add_subparsers(dest="command", required=True)
    replay = sub.add_parser("replay", help="replay inputs, write snapshots, frames and summary")
    replay.add_argument("replay")
    replay.add_argument("--out", required=True)
    replay.add_argument("--snapshot-every", type=int, default=1)
    replay.add_argument("--frames")
    replay.set_defaults(handler=cmd_replay)
    bench = sub.add_parser("bench", help="replay with rendering every tick and report throughput")
    bench.add_argument("replay")
    bench.set_defaults(handler=cmd_bench)
    play = sub.add_parser("play", help="interactive window")
    play.add_argument("--seed", type=int, default=1)
    play.set_defaults(handler=cmd_play)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except UsageError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
