"""Spleef rules and rendering. Everything here is still to be written; see the task spec."""

from __future__ import annotations

import pygame

WIDTH, HEIGHT = 320, 260


def new_game(seed: int):
    """Return the opening state for this seed."""
    raise NotImplementedError("new_game")


def step(state, key: str):
    """Apply one tick with input key (one of . U D L R B); return the resulting state."""
    raise NotImplementedError("step")


def snapshot(state) -> dict:
    """Return the snapshot object for this state."""
    raise NotImplementedError("snapshot")


def render(state, surface: pygame.Surface) -> None:
    """Draw this state onto a WIDTH x HEIGHT surface."""
    raise NotImplementedError("render")
