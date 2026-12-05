"""Typed reads of header fields that came from the env-agent (untrusted, spec 5.7).

A field of the wrong type or range voids the session: an env that breaks the contract cannot
be reasoned about any further.
"""

from __future__ import annotations

from typing import Any

from .errors import SessionLost
from .frames import Header


def int_field(header: Header, key: str, *, minimum: int = 0) -> int:
    value = header.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _violation(header, key, f"an integer >= {minimum}")
    return value


def str_field(header: Header, key: str) -> str:
    value = header.get(key)
    if not isinstance(value, str):
        raise _violation(header, key, "a string")
    return value


def bool_field(header: Header, key: str) -> bool:
    value = header.get(key)
    if not isinstance(value, bool):
        raise _violation(header, key, "a boolean")
    return value


def flag(header: Header, key: str) -> bool:
    """An optional boolean, False when absent."""
    value = header.get(key, False)
    if not isinstance(value, bool):
        raise _violation(header, key, "a boolean")
    return value


def number_field(header: Header, key: str) -> float:
    value: Any = header.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise _violation(header, key, "a non-negative number")
    return float(value)


def end_offsets(header: Header) -> dict[str, int]:
    """The ``end_off`` of a job event: the virtual length of each output stream."""
    ends = header.get("end_off")
    if not isinstance(ends, dict):
        raise SessionLost("protocol", "a job event carries no end_off object")
    result: dict[str, int] = {}
    for stream in ("out", "err"):
        value: Any = ends.get(stream, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SessionLost("protocol", f"invalid end_off.{stream}: {value!r}")
        result[stream] = value
    return result


def _violation(header: Header, key: str, wanted: str) -> SessionLost:
    return SessionLost(
        "protocol", f"{header.get('t')!r} frame field {key!r} is not {wanted}: {header.get(key)!r}"
    )
