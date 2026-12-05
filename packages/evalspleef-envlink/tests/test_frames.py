"""The codec against the normative vectors, byte for byte."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evalspleef.envlink import frames
from evalspleef.envlink.errors import FrameError

VECTORS = Path(__file__).resolve().parents[3] / "envlink" / "spec" / "vectors"


def _cases(name: str, key: str) -> list[dict[str, object]]:
    document = json.loads((VECTORS / name).read_text(encoding="utf-8"))
    assert document["version"] == 1
    return document[key]


@pytest.mark.parametrize(
    "case", _cases("frames.json", "frames"), ids=lambda case: str(case["name"])
)
def test_vector_encode_and_decode(case: dict[str, object]) -> None:
    expected = bytes.fromhex(str(case["frame_hex"]))
    payload = bytes.fromhex(str(case["payload_hex"]))
    header = case["header"]
    assert isinstance(header, dict)
    encoded = frames.encode(header, payload)
    assert encoded == expected, f"{case['name']}: canonical encoding differs"
    decoded = frames.decode(expected)
    assert decoded.header == header
    assert decoded.payload == payload
    assert frames.encode(decoded.header, decoded.payload) == expected


@pytest.mark.parametrize(
    "case", _cases("invalid.json", "invalid"), ids=lambda case: str(case["name"])
)
def test_invalid_vector_rejected(case: dict[str, object]) -> None:
    data = bytes.fromhex(str(case["frame_hex"]))
    with pytest.raises(FrameError) as caught:
        frames.decode(data)
    assert caught.value.code in ("bad_frame", "frame_too_large"), case["reason"]


def test_inner_limit_is_tighter_than_the_hop_limit() -> None:
    header = {"t": "data", "ch": "fput", "rid": "r", "off": 0}
    payload = b"x" * (frames.INNER_FRAME_MAX - len(frames.canonical_json(header)))
    with pytest.raises(FrameError) as caught:
        frames.encode(header, payload, limit=frames.INNER_FRAME_MAX)
    assert caught.value.code == "frame_too_large"
    # The same bytes fit in a hop frame, which is what the relay enforces.
    assert len(frames.encode({"t": "data"}, payload)) <= frames.FRAME_MAX


def test_oversized_frames_are_rejected_on_decode() -> None:
    big = frames.encode({"t": "data"}, b"x" * 40000, limit=100000)
    with pytest.raises(FrameError) as caught:
        frames.decode(big)
    assert caught.value.code == "frame_too_large"


def test_unknown_keys_are_ignored_and_numbers_bounded() -> None:
    frame = frames.encode({"t": "ack", "ack": 3, "future": {"nested": [1, 2]}})
    assert frames.decode(frame).header["future"] == {"nested": [1, 2]}
    bad = b'{"t":"ack","ack":9007199254740993}'
    with pytest.raises(FrameError):
        frames.decode(len(bad).to_bytes(2, "big") + bad)


def test_non_finite_floats_are_not_json() -> None:
    with pytest.raises(ValueError):
        frames.encode({"t": "job", "duration_s": float("nan")})
