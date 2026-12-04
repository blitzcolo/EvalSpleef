"""Batch lifecycle events and their projection (PRD appendix B.1 and B.8).

Appendix B.8 freezes the event type list and has no batch lifecycle type, so a batch move is
recorded the way other batch-level notices are: an ``incident.opened`` event without a trial
id whose payload ``kind`` is ``batch_transition``. :func:`fold_batch_state` is the pure
projection the resident service persists in the ``batch_state`` table.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from evalspleef.core.batch import BatchState
from evalspleef.core.events import EventEnvelope, EventType, new_event_id

__all__ = ["BATCH_TRANSITION", "BatchProjection", "batch_transition_event", "fold_batch_state"]

BATCH_TRANSITION = "batch_transition"


def batch_transition_event(
    batch_id: str,
    move: Mapping[str, Any],
    *,
    ts: str,
    actor: str,
    endpoint_ids: Sequence[str] = (),
) -> EventEnvelope:
    """The event recording ``move``, the payload ``BatchMachine.move`` returned."""
    payload: dict[str, Any] = {
        "kind": BATCH_TRANSITION,
        "from_state": str(move["from_state"]),
        "to_state": str(move["to_state"]),
        "guards_checked": list(move.get("guards_checked", ())),
    }
    if move.get("reason") is not None:
        payload["reason"] = move["reason"]
    if endpoint_ids:
        payload["endpoint_ids"] = sorted(endpoint_ids)
    return EventEnvelope(
        event_id=new_event_id(),
        ts=ts,
        batch_id=batch_id,
        type=EventType.INCIDENT_OPENED,
        actor=actor,
        payload=payload,
    )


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
    after Graded) starts its lifecycle again in the same stream.
    """
    projection = previous
    for event in events:
        if event.type is not EventType.INCIDENT_OPENED or event.trial_id is not None:
            continue
        if event.payload.get("kind") != BATCH_TRANSITION:
            continue
        state = BatchState(str(event.payload["to_state"]))
        if state is BatchState.RUNNING:
            endpoints = tuple(str(e) for e in event.payload.get("endpoint_ids", ()))
        else:
            endpoints = projection.endpoint_ids if projection is not None else ()
        projection = BatchProjection(state, endpoints)
    return projection
