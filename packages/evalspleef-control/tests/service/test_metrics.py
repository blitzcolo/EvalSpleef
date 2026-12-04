"""NFR-04/06 measurements computed from recorded batch events."""

from __future__ import annotations

from typing import Any

from evalspleef.control.batch.lifecycle import batch_transition_event
from evalspleef.control.probes.clock import iso_utc
from evalspleef.control.service import Percentiles, batch_metrics
from evalspleef.core.events import EventEnvelope, EventType

from .conftest import BATCH, START


def event(event_type: EventType, at_s: float, **payload: Any) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"evt_{event_type}_{at_s}",
        ts=iso_utc(START + at_s),
        batch_id=BATCH,
        type=event_type,
        actor="test",
        trial_id="t" if event_type is not EventType.INCIDENT_OPENED else None,
        payload=payload,
    )


def running(at_s: float) -> EventEnvelope:
    move = {"from_state": "frozen", "to_state": "running"}
    return batch_transition_event(BATCH, move, ts=iso_utc(START + at_s), actor="test")


def test_throughput_and_start_latency_of_the_latest_run() -> None:
    earlier_run = [
        running(-7200),
        event(EventType.TRIAL_CREATED, -7200),
        event(EventType.TRIAL_SCORED, -7000),
        event(
            EventType.SANDBOX_PROVISIONED, -7100, provider="docker-a", role="agent", start_s=99.0
        ),
    ]
    latest_run = [
        running(0),
        *(event(EventType.TRIAL_CREATED, 0) for _ in range(4)),
        *(
            event(EventType.SANDBOX_PROVISIONED, n, provider="docker-a", role="agent", start_s=n)
            for n in range(1, 11)
        ),
        event(EventType.SANDBOX_PROVISIONED, 5, provider="docker-a", role="verifier", start_s=2.5),
        event(EventType.SANDBOX_PROVISIONED, 6, provider="docker-a", role="verifier"),
        event(EventType.TRIAL_SCORED, 600),
        event(EventType.TRIAL_SCORED, 1200),
        event(EventType.TRIAL_INVALIDATED, 1800),
        event(EventType.TRIAL_SCORED, 3600),
    ]

    result = batch_metrics(BATCH, earlier_run + latest_run)

    assert (result.trials_finished, result.trials_scored, result.span_s) == (4, 3, 3600.0)
    assert result.trials_per_hour == 4.0
    assert result.start_latency_s == {
        "docker-a/agent": Percentiles(count=10, p50=5.0, p95=10.0, max=10.0),
        "docker-a/verifier": Percentiles(count=1, p50=2.5, p95=2.5, max=2.5),
    }


def test_a_batch_without_finished_trials_has_no_rate() -> None:
    result = batch_metrics(BATCH, [running(0), event(EventType.TRIAL_CREATED, 0)])
    assert (result.trials_finished, result.trials_per_hour, result.start_latency_s) == (0, None, {})
