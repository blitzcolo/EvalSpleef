"""The event journal of one trial: every event the runner appends, and the transitions they carry."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from evalspleef.core.events import EventEnvelope, EventType, new_event_id
from evalspleef.core.state import TrialMachine

from ..batch.executor import PlannedTrial
from ..events import EventStore
from .protocols import Clock

ACTOR = "trial-runner"


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class TrialJournal:
    """Appends one trial's events; a state change always travels in the event that carries it."""

    def __init__(
        self, store: EventStore, clock: Clock, trial: PlannedTrial, machine: TrialMachine
    ) -> None:
        self.store = store
        self.clock = clock
        self.trial = trial
        self.machine = machine

    async def advance(
        self,
        event: str,
        carrier: EventType,
        payload: Mapping[str, Any],
        *,
        actor: str = ACTOR,
    ) -> None:
        """Apply a state-machine event and append the event that carries the transition."""
        before = self.machine.state
        after = self.machine.apply(event, note=str(payload.get("reason", "")))
        await self.emit(
            carrier,
            {
                "transition": {"event": event, "from": before.value, "to": after.value},
                **payload,
            },
            actor=actor,
        )

    async def emit(
        self, event_type: EventType, payload: Mapping[str, Any], *, actor: str = ACTOR
    ) -> None:
        clock = self.clock
        await self.store.append(
            EventEnvelope(
                event_id=new_event_id(clock.now),
                ts=iso(clock.now()),
                batch_id=self.trial.batch_id,
                type=event_type,
                actor=actor,
                trial_id=self.trial.trial_id,
                payload=dict(payload),
            )
        )
