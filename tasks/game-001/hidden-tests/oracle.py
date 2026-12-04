"""game-001 oracle: an independent, standard-library model of the instruction.md spec.

It owns the expected behaviour on the verification side: the tick rules, the snapshot
and state-hash format, and a pure-Python raster of the 320x260 frame. Neither reference
solution imports it, so a reference passing the hidden tests means two independent
implementations agree with this one.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

W, H = 16, 12
SPAWN = (8, 6)
MOD = 2**31
DELTA = {"U": (0, -1), "D": (0, 1), "L": (-1, 0), "R": (1, 0)}
COOLDOWN = 4
CRUMBLE_EVERY = 8
SURVIVAL_EVERY = 30
GEM_POINTS = 10
FRAME_W, FRAME_H = 320, 260
CELL, HUD = 20, 20
FACING_MARK = {"U": (8, 3), "D": (8, 13), "L": (3, 8), "R": (13, 8)}
COLORS = {
    "hud": (24, 24, 32),
    "hud_over": (120, 20, 20),
    "line": (150, 150, 140),
    "floor": (198, 198, 186),
    "hole": (20, 20, 28),
    "gem": (60, 200, 220),
    "player": (250, 180, 40),
    "facing": (40, 40, 40),
    "life": (220, 60, 60),
}


class Sim:
    def __init__(self, seed: int) -> None:
        self.tick = 0
        self.rng = seed
        self.holes: set[tuple[int, int]] = set()
        self.player = SPAWN
        self.facing = "U"
        self.lives = 3
        self.score = 0
        self.cooldown = 0
        self.game_over = False
        self.gem: tuple[int, int] | None = None
        self.gem = self._pick({self.player})

    def _pick(self, exclude: set) -> tuple[int, int] | None:
        cells = [
            (x, y)
            for y in range(H)
            for x in range(W)
            if (x, y) not in self.holes and (x, y) not in exclude
        ]
        if not cells:
            return None
        self.rng = (self.rng * 1103515245 + 12345) % MOD
        return cells[self.rng % len(cells)]

    def step(self, key: str) -> None:
        if self.game_over:
            self.tick += 1
            return
        if self.cooldown > 0:
            self.cooldown -= 1
        if key in DELTA:
            self.facing = key
            dx, dy = DELTA[key]
            x, y = self.player[0] + dx, self.player[1] + dy
            if 0 <= x < W and 0 <= y < H:
                self.player = (x, y)
        elif key == "B" and self.cooldown == 0:
            dx, dy = DELTA[self.facing]
            target = (self.player[0] + dx, self.player[1] + dy)
            inside = 0 <= target[0] < W and 0 <= target[1] < H
            if inside and target not in self.holes and target not in (SPAWN, self.gem):
                self.holes.add(target)
                self.cooldown = COOLDOWN
        if self.gem is not None and self.player == self.gem:
            self.score += GEM_POINTS
            self.gem = self._pick({self.player})
        if (self.tick + 1) % CRUMBLE_EVERY == 0:
            cell = self._pick({self.player, SPAWN, self.gem})
            if cell is not None:
                self.holes.add(cell)
        if self.player in self.holes:
            self.lives -= 1
            if self.lives == 0:
                self.game_over = True
            else:
                self.player = SPAWN
                self.facing = "U"
                self.cooldown = 0
        if not self.game_over and (self.tick + 1) % SURVIVAL_EVERY == 0:
            self.score += 1
        self.tick += 1

    def snapshot(self) -> dict:
        grid = [
            "".join("." if (x, y) in self.holes else "#" for x in range(W)) for y in range(H)
        ]
        return {
            "tick": self.tick,
            "rng": self.rng,
            "grid": grid,
            "player": list(self.player),
            "facing": self.facing,
            "lives": self.lives,
            "score": self.score,
            "cooldown": self.cooldown,
            "gem": list(self.gem) if self.gem is not None else None,
            "game_over": self.game_over,
        }


def canonical(snap: dict) -> str:
    return json.dumps(snap, sort_keys=True, separators=(",", ":"))


def state_hash(snap: dict) -> str:
    return hashlib.sha256(canonical(snap).encode("utf-8")).hexdigest()


def load_replay(path: Path) -> tuple[int, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["seed"], data["inputs"]


def run(seed: int, inputs: str) -> list[dict]:
    """Snapshots after every tick, index i = state after i ticks (index 0 = opening)."""
    sim = Sim(seed)
    snaps = [sim.snapshot()]
    for key in inputs:
        sim.step(key)
        snaps.append(sim.snapshot())
    return snaps


def summary(snaps: list[dict]) -> dict:
    final = snaps[-1]
    return {
        "ticks": final["tick"],
        "score": final["score"],
        "lives": final["lives"],
        "game_over": final["game_over"],
        "state_hash": state_hash(final),
    }


def raster(snap: dict) -> bytes:
    """RGB bytes of the frame the spec defines for this snapshot (row-major, 3 bytes/px)."""
    buf = bytearray(FRAME_W * FRAME_H * 3)

    def fill(left: int, top: int, width: int, height: int, color: tuple[int, int, int]) -> None:
        row = bytes(color) * width
        for y in range(top, top + height):
            offset = (y * FRAME_W + left) * 3
            buf[offset : offset + width * 3] = row

    over = snap["game_over"]
    fill(0, 0, FRAME_W, HUD, COLORS["hud_over" if over else "hud"])
    fill(0, HUD, FRAME_W, FRAME_H - HUD, COLORS["line"])
    for y, line in enumerate(snap["grid"]):
        for x, cell in enumerate(line):
            fill(x * CELL, HUD + y * CELL, CELL - 1, CELL - 1, COLORS["floor" if cell == "#" else "hole"])
    if snap["gem"] is not None:
        gx, gy = snap["gem"]
        fill(gx * CELL + 6, HUD + gy * CELL + 6, 8, 8, COLORS["gem"])
    if not over:
        px, py = snap["player"]
        ox, oy = px * CELL, HUD + py * CELL
        fill(ox + 3, oy + 3, 14, 14, COLORS["player"])
        mx, my = FACING_MARK[snap["facing"]]
        fill(ox + mx, oy + my, 4, 4, COLORS["facing"])
    for i in range(snap["lives"]):
        fill(4 + 16 * i, 4, 12, 12, COLORS["life"])
    return bytes(buf)
