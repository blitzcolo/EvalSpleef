#!/usr/bin/env python3
"""Regenerate the game-001 replay corpus and its oracle expectations.

    python3 hidden-tests/gen_replays.py

Writes hidden-tests/replays/*.json, hidden-tests/expected.json and the agent-visible
starter/replays/demo.json + starter/expected/demo-summary.json. Output is a pure function
of the constants below, so rerunning it is a no-op unless the oracle or this file changes;
after a rerun refresh hidden-tests/locks.sha256.
"""

from __future__ import annotations

import json
from pathlib import Path

import oracle

HERE = Path(__file__).resolve().parent
STARTER = HERE.parent / "starter"

HANDCRAFTED = {
    "r01-walls": (7, "UUUUUUUU" + "LLLLLLLLLL" + "DDDDDDDDDDDDDD" + "RRRRRRRRRRRRRRRRRR" + "UUUU.."),
    "r02-break": (
        99,
        "B....B" + "RB...." + "LLB...B" + "DB" + "UUUUUUB" + "...." + "RRRRRRRRRB...." + "L.B" + ".....",
    ),
    "r03-fall": (3, "B" + "U" + "....B" + "U" + "....B" + "U" + "RRRRBBBB" + "." * 50),
    "r08-empty": (0, ""),
}

GENERATED = {
    "r04-steady": (11, 400),
    "r05-falls": (2026, 400),
    "r06-crumble": (424242, 400),
    "r07-max-seed": (2**31 - 1, 400),
    "bench": (5150, 1200),
}

DEMO = (20261204, 240)

INVALID = {
    "bad-format": {"format": "spleef-replay/2", "seed": 1, "inputs": "..."},
    "bad-char": {"format": "spleef-replay/1", "seed": 1, "inputs": "..X.."},
    "seed-too-large": {"format": "spleef-replay/1", "seed": 2**31, "inputs": "..."},
    "seed-bool": {"format": "spleef-replay/1", "seed": True, "inputs": "..."},
    "missing-inputs": {"format": "spleef-replay/1", "seed": 1},
}
NOT_JSON = "{oops"


def generate_inputs(seed: int, ticks: int) -> str:
    """Play with a private LCG: a quarter of ticks walk toward the gem, and steps into a
    known hole are usually replaced by '.', so long replays keep collecting and surviving."""
    sim = oracle.Sim(seed)
    state = seed ^ 0x5DEECE6
    out = []
    for _ in range(ticks):
        state = (state * 6364136223846793005 + 1442695040888963407) % 2**64
        roll = state >> 33
        key = "..UUDDLLRRRB"[roll % 12]
        if roll % 4 == 0 and sim.gem is not None and not sim.game_over:
            gx, gy = sim.gem
            px, py = sim.player
            if gx != px:
                key = "R" if gx > px else "L"
            elif gy != py:
                key = "D" if gy > py else "U"
        if key in oracle.DELTA and roll % 40:
            dx, dy = oracle.DELTA[key]
            target = (sim.player[0] + dx, sim.player[1] + dy)
            if target in sim.holes:
                key = "."
        out.append(key)
        sim.step(key)
    return "".join(out)


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")


def replay_doc(seed: int, inputs: str) -> dict:
    return {"format": "spleef-replay/1", "seed": seed, "inputs": inputs}


def main() -> None:
    corpus = dict(HANDCRAFTED)
    for name, (seed, ticks) in GENERATED.items():
        corpus[name] = (seed, generate_inputs(seed, ticks))
    expected = {}
    for name, (seed, inputs) in sorted(corpus.items()):
        write_json(HERE / "replays" / f"{name}.json", replay_doc(seed, inputs))
        expected[name] = oracle.summary(oracle.run(seed, inputs))
    for name, doc in INVALID.items():
        write_json(HERE / "replays" / "invalid" / f"{name}.json", doc)
    (HERE / "replays" / "invalid" / "not-json.json").write_text(NOT_JSON, encoding="utf-8")
    write_json(HERE / "expected.json", expected)

    seed, ticks = DEMO
    demo_inputs = generate_inputs(seed, ticks)
    write_json(STARTER / "replays" / "demo.json", replay_doc(seed, demo_inputs))
    write_json(STARTER / "expected" / "demo-summary.json", oracle.summary(oracle.run(seed, demo_inputs)))


if __name__ == "__main__":
    main()
