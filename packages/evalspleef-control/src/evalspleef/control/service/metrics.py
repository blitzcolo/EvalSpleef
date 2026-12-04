"""Throughput and sandbox start latency of a batch, as a pure function of its events (NFR-04/06).

Throughput counts finished trial records (``trial.scored`` and ``trial.invalidated``) over the
span from the first ``trial.created`` to the last finish of the batch's latest run (events
after its latest move into Running), so a rerun in the same stream is measured on its own.
Start latency is the ``start_s`` of each ``sandbox.provisioned`` event: request to running
sandbox, carrier quota waiting excluded; events recorded before that field existed are not
counted. Percentiles use the nearest-rank method.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from evalspleef.control.batch.lifecycle import BATCH_TRANSITION
from evalspleef.core.batch import BatchState
from evalspleef.core.events import EventEnvelope, EventType

__all__ = ["BatchMetrics", "Percentiles", "batch_metrics", "nearest_rank"]

_FINISHED = (EventType.TRIAL_SCORED, EventType.TRIAL_INVALIDATED)


@dataclass(frozen=True)
class Percentiles:
    count: int
    p50: float
    p95: float
    max: float


@dataclass(frozen=True)
class BatchMetrics:
    batch_id: str
    trials_finished: int
    trials_scored: int
    span_s: float
    trials_per_hour: float | None
    """None when the span is zero (no trial finished after a creation)."""
    start_latency_s: Mapping[str, Percentiles]
    """Keyed ``<provider>/<role>``."""


def nearest_rank(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(math.ceil(q * len(ordered)) - 1, 0)]


def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def _latest_run(events: Sequence[EventEnvelope]) -> Sequence[EventEnvelope]:
    starts = [
        position
        for position, event in enumerate(events)
        if event.type is EventType.INCIDENT_OPENED
        and event.payload.get("kind") == BATCH_TRANSITION
        and event.payload.get("to_state") == BatchState.RUNNING.value
    ]
    return events[starts[-1] :] if starts else events


def batch_metrics(batch_id: str, events: Iterable[EventEnvelope]) -> BatchMetrics:
    run = _latest_run(list(events))
    created = [_epoch(e.ts) for e in run if e.type is EventType.TRIAL_CREATED]
    finished = [e for e in run if e.type in _FINISHED]
    span_s = max(_epoch(e.ts) for e in finished) - min(created) if created and finished else 0.0
    latencies: dict[str, list[float]] = {}
    for event in run:
        start_s = event.payload.get("start_s")
        if event.type is EventType.SANDBOX_PROVISIONED and isinstance(start_s, int | float):
            key = f"{event.payload.get('provider')}/{event.payload.get('role')}"
            latencies.setdefault(key, []).append(float(start_s))
    return BatchMetrics(
        batch_id=batch_id,
        trials_finished=len(finished),
        trials_scored=sum(1 for e in finished if e.type is EventType.TRIAL_SCORED),
        span_s=span_s,
        trials_per_hour=len(finished) * 3600.0 / span_s if span_s > 0 else None,
        start_latency_s={
            key: Percentiles(
                count=len(values),
                p50=nearest_rank(values, 0.5),
                p95=nearest_rank(values, 0.95),
                max=max(values),
            )
            for key, values in sorted(latencies.items())
        },
    )
