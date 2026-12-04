# Spleef

A small deterministic arena game on pygame. One recorded input sequence (a replay) must
always produce the same states and the same frames, so the game can be checked by script.

## Layout

| Path | What it is |
| --- | --- |
| `spleef/app.py` | Command line: `replay`, `bench`, `play`; replay file loading and output writing |
| `spleef/game.py` | Game rules and rendering (`new_game`, `step`, `snapshot`, `render`), not written yet |
| `replays/demo.json` | Sample replay |
| `expected/demo-summary.json` | `summary.json` the sample replay must produce |
| `tests/test_public.py` | Visible tests (do not edit) |

## Commands

    python3 -m unittest discover -s tests -v
    python3 -m spleef replay replays/demo.json --out /tmp/demo --frames 0,120
    python3 -m spleef bench replays/demo.json
    python3 -m spleef play --seed 1        # needs a display

The environment has Python 3.12 and pygame 2.6, no network and no display;
`SDL_VIDEODRIVER=dummy` is set, so replay, frame capture and bench run headless.
Only the standard library and pygame are available.
