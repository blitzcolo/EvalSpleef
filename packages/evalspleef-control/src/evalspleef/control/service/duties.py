"""The scheduled duties of the resident service, each idempotent (PLAN D11).

Every duty reads its inputs from the stores and the event log and writes through the existing
components (endpoint manager, lease manager, trial operations), so running it twice, or after
a restart, changes nothing the first run already did. Event-derived state (the batch
projection, cold-start history) is rebuilt from the log whenever this instance becomes leader.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from evalspleef.control.batch.lifecycle import (
    BatchProjection,
    batch_transition_event,
    fold_batch_state,
)
from evalspleef.control.batch.operations import TrialOperations
from evalspleef.control.endpoints import EndpointManager, HealthLoop
from evalspleef.control.events.base import EventStore
from evalspleef.control.leases import LeaseManager
from evalspleef.control.probes.clock import Clock, iso_utc
from evalspleef.control.store.batches import BatchStateRepository, BatchStateRow
from evalspleef.control.store.hosts import HOST_LOSS_S, HOST_STREAM, HostInventory
from evalspleef.control.store.repos import (
    EndpointRepository,
    GradeRepository,
    HostRepository,
    TrialRepository,
)
from evalspleef.core.batch import BatchMachine, BatchState
from evalspleef.core.events import EventEnvelope, EventType
from evalspleef.spi.model import EndpointState

from .alerts import (
    ALERT_STREAM,
    Alert,
    AlertKind,
    AlertLog,
    cold_start_alerts,
    heartbeat_alerts,
    quota_alerts,
    token_alerts,
)
from .batch_owner import BatchOwnerLeases

__all__ = ["Duties", "DutyConfig", "ServiceStores"]

_ACTOR = "control-service"


@dataclass(frozen=True)
class DutyConfig:
    max_pause_s: int = 1800
    """Manual-pause window (P5), the same rule as ``spleef trials expire-paused``."""
    heartbeat_timeout_s: float = 120.0
    host_loss_s: float = HOST_LOSS_S
    """A host whose persisted heartbeat is older turns lost (TECH-DESIGN 7.5)."""
    cold_start_window_s: float = 3600.0
    cold_start_threshold: int = 3
    token_warn_days: int = 14
    service_streams: frozenset[str] = frozenset({ALERT_STREAM, "endpoints", HOST_STREAM})
    """Event streams that belong to no batch."""


@dataclass(frozen=True)
class ServiceStores:
    events: EventStore
    batches: BatchStateRepository
    trials: TrialRepository
    grades: GradeRepository
    hosts: HostRepository
    endpoints: EndpointRepository
    owners: BatchOwnerLeases


@dataclass
class _Replay:
    """Event-derived state, rebuilt from sequence 0 when this instance becomes leader."""

    cursors: dict[str, int] = field(default_factory=dict)
    projections: dict[str, BatchProjection | None] = field(default_factory=dict)
    cold_starts: list[EventEnvelope] = field(default_factory=list)


class Duties:
    def __init__(
        self,
        stores: ServiceStores,
        *,
        alerts: AlertLog,
        clock: Clock,
        endpoint_manager: EndpointManager | None,
        lease_manager: LeaseManager | None,
        hf_token_expiry: Mapping[str, date],
        config: DutyConfig | None = None,
    ) -> None:
        self._stores = stores
        self._alerts = alerts
        self._clock = clock
        self._endpoints = endpoint_manager
        self._leases = lease_manager
        self._token_expiry = hf_token_expiry
        self._cfg = config or DutyConfig()
        self._replay = _Replay()

    async def on_leadership(self) -> None:
        """Forget derived state and reload raised alert keys; the next run replays the log."""
        self._replay = _Replay()
        await self._alerts.load()

    # -- event projection --------------------------------------------------------------

    async def project(self) -> None:
        """Fold new events into ``batch_state`` and raise the alerts they imply."""
        events = self._stores.events
        replay = self._replay
        for stream in await events.batch_ids():
            if stream == ALERT_STREAM:
                continue
            new = await events.read(stream, after_seq=replay.cursors.get(stream, 0))
            if not new:
                continue
            replay.cursors[stream] = replay.cursors.get(stream, 0) + len(new)
            replay.cold_starts.extend(e for e in new if e.type is EventType.ENDPOINT_COLD_START)
            if stream in self._cfg.service_streams:
                continue
            await self._raise(quota_alerts(stream, new))
            before = replay.projections.get(stream)
            after = fold_batch_state(new, before)
            replay.projections[stream] = after
            if after is not None:
                await self._stores.batches.upsert(
                    BatchStateRow(
                        batch_id=stream,
                        state=str(after.state),
                        endpoint_ids=after.endpoint_ids,
                        last_seq=replay.cursors[stream],
                        updated_at=iso_utc(self._clock.now()),
                    )
                )
        horizon = self._clock.now() - self._cfg.cold_start_window_s
        replay.cold_starts = [e for e in replay.cold_starts if _epoch(e.ts) >= horizon]
        await self._raise(
            cold_start_alerts(
                replay.cold_starts,
                window_s=self._cfg.cold_start_window_s,
                threshold=self._cfg.cold_start_threshold,
            )
        )

    # -- batches -----------------------------------------------------------------------

    async def reap_orphans(self) -> None:
        """``reap(labels={batch})`` for every known batch (TECH-DESIGN section 10, Cleanup)."""
        if self._leases is None:
            return
        for row in await self._stores.batches.list_all():
            count = await self._leases.reap_once(row.batch_id)
            if count > 0:
                key = f"{AlertKind.ORPHAN_SANDBOX}:{row.batch_id}:{int(self._clock.now())}"
                await self._raise(
                    [Alert(AlertKind.ORPHAN_SANDBOX, key, row.batch_id, {"reaped": count})]
                )

    async def abort_dead(self) -> None:
        """Running batches whose owner lease lapsed move to the terminal Aborted state.

        The fence comes first and the log is read after it: an owner writes its move out of
        Running before it releases the lease, so a batch that finished is seen as finished.
        A Running batch with no owner lease row predates owner leases and is left alone.
        The trials an aborted run left unfinished are invalidated right after the move, and
        again for every batch already Aborted, so a duty that died in between catches up.
        """
        aborted = False
        for row in await self._stores.batches.list_all():
            if row.state == BatchState.ABORTED.value:
                await self._close_aborted(row.batch_id)
                continue
            if row.state != BatchState.RUNNING.value:
                continue
            owner = await self._stores.owners.get(row.batch_id)
            if owner is None or not await self._stores.owners.fence(row.batch_id):
                continue
            latest = fold_batch_state(await self._stores.events.read(row.batch_id))
            if latest is None or latest.state is not BatchState.RUNNING:
                continue
            move = BatchMachine(BatchState.RUNNING).move(
                BatchState.ABORTED, reason="owner_lease_expired"
            )
            lapsed = iso_utc(owner.expires_at)
            await self._stores.events.append(
                batch_transition_event(
                    row.batch_id,
                    {**move, "owner": owner.holder, "owner_lease_expired_at": lapsed},
                    ts=iso_utc(self._clock.now()),
                    actor=_ACTOR,
                )
            )
            key = f"{AlertKind.BATCH_ABORTED}:{row.batch_id}:{owner.acquired_at}"
            detail = {"owner": owner.holder, "owner_lease_expired_at": lapsed}
            await self._raise([Alert(AlertKind.BATCH_ABORTED, key, row.batch_id, detail)])
            await self._close_aborted(row.batch_id)
            aborted = True
        if aborted:
            await self.project()

    async def _close_aborted(self, batch_id: str) -> None:
        await self._operations().close_aborted(batch_id, reason="owner_lease_expired")

    async def expire_paused(self) -> None:
        """Invalidate trials paused for a human past the window (P5, appendix B.6)."""
        operations = self._operations()
        for row in await self._stores.batches.list_all():
            await operations.expire_paused(row.batch_id, max_pause_s=self._cfg.max_pause_s)

    def _operations(self) -> TrialOperations:
        return TrialOperations(
            events=self._stores.events,
            trials=self._stores.trials,
            grades=self._stores.grades,
            now=lambda: iso_utc(self._clock.now()),
            owner_alive=self._owner_alive,
        )

    async def _owner_alive(self, batch_id: str) -> bool:
        owner = await self._stores.owners.get(batch_id)
        return owner is not None and owner.expires_at > self._clock.now()

    # -- endpoints ---------------------------------------------------------------------

    async def expire_tickets(self) -> None:
        """Assisted deploy tickets open past 24 h fail their endpoint (FR-MOD-03)."""
        if self._endpoints is not None:
            await self._endpoints.expire_tickets()

    async def refresh_endpoints(self) -> None:
        """Advance API-mode deployments the provider reports ready (deploying -> verifying)."""
        if self._endpoints is None:
            return
        for row in await self._stores.endpoints.list_by_state(EndpointState.DEPLOYING.value):
            await self._endpoints.refresh(row.endpoint_id)

    async def health(self) -> None:
        """The 60 s health loop over Running batches' endpoints, plus the idle-spin check."""
        if self._endpoints is not None:
            await HealthLoop(self._endpoints, self._running_batches, clock=self._clock).tick()

    async def _running_batches(self) -> Mapping[str, Sequence[str]]:
        return {
            row.batch_id: row.endpoint_ids
            for row in await self._stores.batches.list_all()
            if row.state == BatchState.RUNNING.value
        }

    # -- hosts -------------------------------------------------------------------------

    async def hosts_lost(self) -> None:
        """Hosts silent past the loss window turn ``lost`` with a ``host.lost`` event.

        Their trials are not moved here: a trial runs in the ``batch run`` process that serves
        the host's gateway, which closes a lost host's tunnel so the trial fails there through
        its own transitions; a run that died leaves its trials to ``abort-dead``.
        """
        inventory = HostInventory(
            self._stores.hosts, self._stores.events, now=self._clock.now, actor=_ACTOR
        )
        await inventory.mark_silent_lost(self._cfg.host_loss_s)

    # -- alerts from rows --------------------------------------------------------------

    async def scan(self) -> None:
        """Lost hostd heartbeats and HF tokens near expiry."""
        now = self._clock.now()
        hosts = await self._stores.hosts.list_all()
        await self._raise(heartbeat_alerts(hosts, now=now, timeout_s=self._cfg.heartbeat_timeout_s))
        today = datetime.fromtimestamp(now, UTC).date()
        await self._raise(
            token_alerts(
                self._token_expiry, today=today, warn_within_days=self._cfg.token_warn_days
            )
        )

    async def _raise(self, alerts: Sequence[Alert]) -> None:
        for alert in alerts:
            await self._alerts.raise_alert(alert)


def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
