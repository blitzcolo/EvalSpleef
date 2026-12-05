"""Frame codec (envlink/spec/protocol.md section 2).

A frame is ``u16 header_len | UTF-8 JSON header | payload``. Headers are written canonically
(keys sorted by code point, no whitespace, non-ASCII and ``<>&`` unescaped) so every
implementation produces the bytes of ``envlink/spec/vectors/frames.json``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .errors import FrameError

FRAME_MAX = 32768
"""Largest hop frame, everything nested included."""
INNER_FRAME_MAX = 32000
"""Largest end-to-end frame, so that it fits inside a ``fwd`` hop frame."""
HEADER_MAX = 4096

_INT_BOUND = 2**53 - 1

Header = dict[str, Any]


@dataclass(frozen=True)
class Frame:
    header: Header
    payload: bytes = field(default=b"")

    @property
    def type(self) -> str:
        kind: str = self.header["t"]
        return kind


def canonical_json(value: object) -> bytes:
    """The canonical JSON bytes the spec prescribes for headers (and token payloads)."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def encode(header: Header, payload: bytes = b"", *, limit: int = FRAME_MAX) -> bytes:
    """Encode one frame; ``limit`` is ``INNER_FRAME_MAX`` for end-to-end frames."""
    if not isinstance(header.get("t"), str):
        raise FrameError("bad_frame", "header has no string 't'")
    text = canonical_json(header)
    if len(text) > HEADER_MAX:
        raise FrameError("frame_too_large", f"header of {len(text)} bytes exceeds {HEADER_MAX}")
    frame = len(text).to_bytes(2, "big") + text + payload
    if len(frame) > limit:
        raise FrameError("frame_too_large", f"frame of {len(frame)} bytes exceeds {limit}")
    return frame


def decode(data: bytes, *, limit: int = FRAME_MAX) -> Frame:
    """Decode one frame, rejecting everything ``envlink/spec/vectors/invalid.json`` lists."""
    if len(data) > limit:
        raise FrameError("frame_too_large", f"frame of {len(data)} bytes exceeds {limit}")
    if len(data) < 2:
        raise FrameError("bad_frame", "fewer than 2 bytes")
    header_len = int.from_bytes(data[:2], "big")
    if header_len > HEADER_MAX:
        raise FrameError("bad_frame", f"header of {header_len} bytes exceeds {HEADER_MAX}")
    if 2 + header_len > len(data):
        raise FrameError("bad_frame", "header_len exceeds the remaining bytes")
    try:
        text = data[2 : 2 + header_len].decode("utf-8")
        header = json.loads(text, parse_int=_bounded_int, parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise FrameError("bad_frame", f"header is not valid UTF-8 JSON: {exc}") from None
    if not isinstance(header, dict):
        raise FrameError("bad_frame", "header is not a JSON object")
    if not isinstance(header.get("t"), str):
        raise FrameError("bad_frame", "header has no string 't'")
    return Frame(header, bytes(data[2 + header_len :]))


def _bounded_int(text: str) -> int:
    value = int(text)
    if abs(value) > _INT_BOUND:
        raise ValueError(f"integer {text} is outside the signed 53-bit range")
    return value


def _no_constant(text: str) -> object:
    raise ValueError(f"{text} is not valid JSON")
