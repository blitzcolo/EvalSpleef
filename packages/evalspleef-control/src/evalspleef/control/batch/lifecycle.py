"""Batch lifecycle events and their projection (PRD appendix B.1 and B.8).

A batch move is a ``batch.transitioned`` event without a trial id. Logs written before that
type existed recorded a move as ``incident.opened`` with payload ``kind: batch_transition``;
:func:`is_batch_transition` reads both, so old event stores still project. Events are never
rewritten. :func:`fold_batch_state` is the pure projection the resident service persists in
the ``batch_state`` table.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from evalspleef.core.batch import BatchState
from evalspleef.core.events import EventEnvelope, EventType, new_event_id

__all__ = [
    "BatchProjection",
    "batch_transition_event",
    "fold_batch_state",
    "is_batch_transition",
]

_LEGACY_KIND = "batch_transition"


def batch_transition_event(
    batch_id: str,
    move: Mapping[str, Any],
    *,
    ts: str,
    actor: str,
    endpoint_ids: Sequence[str] = (),
) -> EventEnvelope:
    """The event recording ``move``, the payload ``BatchMachine.move`` returned.

    Keys the caller added to ``move`` (an abort's owner lease, say) are kept as they are.
    """
    payload: dict[str, Any] = {**move, "guards_checked": list(move.get("guards_checked", ()))}
    if endpoint_ids:
        payload["endpoint_ids"] = sorted(endpoint_ids)
    return EventEnvelope(
        event_id=new_event_id(),
        ts=ts,
        batch_id=batch_id,
        type=EventType.BATCH_TRANSITIONED,
        actor=actor,
        payload=payload,
    )


def is_batch_transition(event: EventEnvelope) -> bool:
    """Whether ``event`` records a batch move, in the current or the legacy encoding."""
    if event.trial_id is not None:
        return False
    if event.type is EventType.BATCH_TRANSITIONED:
        return True
    return event.type is EventType.INCIDENT_OPENED and event.payload.get("kind") == _LEGACY_KIND


@dataclass(frozen=True)
class BatchProjection:
    state: BatchState
    endpoint_ids: tuple[str, ...]
    """The endpoints named by the latest move into Running."""


def fold_batch_state(
    events: Iterable[EventEnvelope], previous: BatchProjection | None = None
) -> BatchProjection | None:
    """Fold batch transition events onto ``previous``; None while the batch has none.

    The latest transition wins: a batch id rerun from the same config (a new Draft -> Frozen
    after Graded or Aborted) starts its lifecycle again in the same stream.
    """
    projection = previous
    for event in events:
        if not is_batch_transition(event):
            continue
        state = BatchState(str(event.payload["to_state"]))
        if state is BatchState.RUNNING:
            endpoints = tuple(str(e) for e in event.payload.get("endpoint_ids", ()))
        else:
            endpoints = projection.endpoint_ids if projection is not None else ()
        projection = BatchProjection(state, endpoints)
    return projection
