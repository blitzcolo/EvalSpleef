"""Operator alerts of the resident service (PRD FR-OPS-03, TECH-DESIGN section 12).

An alert is an ``alert.raised`` event in the ``control`` stream; ``spleef service alerts``
lists that stream. Logs written before that type existed recorded an alert as
``incident.opened`` with payload ``kind: alert``; :func:`alerts_in` reads both, so an upgraded
service keeps the keys an older one raised. A failed duty stays an ``incident.opened`` notice
(``kind: duty_failed``) in the same stream: it is an incident, not an alert. Every
alert carries a deduplication key naming one occurrence (a batch's quota, a token's expiry
date, an hour of cold starts), so re-running a duty, or a new leader replaying the log, never
raises the same alert twice. The detectors are pure functions of rows, events and the time.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any

from evalspleef.control.endpoints.manager import IdleSpinAlert
from evalspleef.control.events.base import EventStore
from evalspleef.control.hf.tokens import check_token_expiry
from evalspleef.control.probes.clock import Clock, iso_utc
from evalspleef.control.store.rows import HostRow
from evalspleef.core.events import EventEnvelope, EventType, new_event_id

__all__ = [
    "ALERT_STREAM",
    "Alert",
    "AlertKind",
    "AlertLog",
    "alerts_in",
    "cold_start_alerts",
    "heartbeat_alerts",
    "quota_alerts",
    "token_alerts",
]

ALERT_STREAM = "control"
_LEGACY_KIND = "alert"


class AlertKind(StrEnum):
    ORPHAN_SANDBOX = "orphan_sandbox"
    QUOTA_NEAR = "quota_near"
    QUOTA_EXCEEDED = "quota_exceeded"
    HF_TOKEN_EXPIRING = "hf_token_expiring"
    FREQUENT_COLD_STARTS = "frequent_cold_starts"
    HEARTBEAT_LOST = "heartbeat_lost"
    ENDPOINT_IDLE = "endpoint_idle"
    BATCH_ABORTED = "batch_aborted"


@dataclass(frozen=True)
class Alert:
    kind: AlertKind
    key: str
    subject: str
    """The batch, endpoint, host or token reference the alert is about."""
    detail: Mapping[str, Any] = field(default_factory=dict)
    ts: str | None = None
    """When it was raised; set on alerts read back from the log."""


def _instant(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC).timestamp()


def alerts_in(events: Iterable[EventEnvelope]) -> list[Alert]:
    """The alerts recorded in ``events`` (the ``control`` stream), in log order."""
    return [
        Alert(
            kind=AlertKind(str(event.payload["alert"])),
            key=str(event.payload["key"]),
            subject=str(event.payload["subject"]),
            detail=dict(event.payload.get("detail") or {}),
            ts=event.ts,
        )
        for event in events
        if event.type is EventType.ALERT_RAISED
        or (event.type is EventType.INCIDENT_OPENED and event.payload.get("kind") == _LEGACY_KIND)
    ]


def quota_alerts(batch_id: str, events: Iterable[EventEnvelope]) -> list[Alert]:
    """Batch budget notices and carrier quota exhaustion, one alert per batch and dimension."""
    alerts: list[Alert] = []
    for event in events:
        payload = event.payload
        if event.type is EventType.BUDGET_THRESHOLD and payload.get("dimension") == "batch_usd":
            exceeded = float(payload.get("threshold", 0.0)) >= 1.0
            kind = AlertKind.QUOTA_EXCEEDED if exceeded else AlertKind.QUOTA_NEAR
            detail = {"used_usd": payload.get("used"), "limit_usd": payload.get("limit")}
            alerts.append(Alert(kind, f"{kind}:{batch_id}:batch_usd", batch_id, detail))
        elif event.type is EventType.INCIDENT_OPENED and (
            payload.get("kind") == "sandbox_quota_exhausted"
        ):
            provider = str(payload.get("provider"))
            key = f"{AlertKind.QUOTA_EXCEEDED}:{batch_id}:sandbox:{provider}"
            detail = {"provider": provider, "waited_s": payload.get("waited_s")}
            alerts.append(Alert(AlertKind.QUOTA_EXCEEDED, key, batch_id, detail))
    return alerts


def cold_start_alerts(
    events: Sequence[EventEnvelope], *, window_s: float, threshold: int
) -> list[Alert]:
    """``threshold`` or more cold starts of one endpoint within ``window_s`` (FR-OPS-03).

    At most one alert per endpoint and clock hour: the key is the hour of the cold start that
    completed the burst, so the same history always yields the same keys.
    """
    by_endpoint: dict[str, list[float]] = {}
    alerts: list[Alert] = []
    for event in events:
        if event.type is not EventType.ENDPOINT_COLD_START:
            continue
        endpoint_id = str(event.payload.get("endpoint_id"))
        moment = _instant(event.ts)
        recent = [t for t in by_endpoint.get(endpoint_id, []) if moment - t < window_s]
        recent.append(moment)
        by_endpoint[endpoint_id] = recent
        if len(recent) >= threshold:
            key = f"{AlertKind.FREQUENT_COLD_STARTS}:{endpoint_id}:{event.ts[:13]}"
            detail = {"cold_starts": len(recent), "window_s": window_s}
            alerts.append(Alert(AlertKind.FREQUENT_COLD_STARTS, key, endpoint_id, detail))
    return alerts


def heartbeat_alerts(hosts: Iterable[HostRow], *, now: float, timeout_s: float) -> list[Alert]:
    """Active hosts whose last hostd heartbeat is older than ``timeout_s``."""
    alerts: list[Alert] = []
    for host in hosts:
        if host.state != "active" or not host.last_heartbeat:
            continue
        age_s = now - _instant(host.last_heartbeat)
        if age_s > timeout_s:
            key = f"{AlertKind.HEARTBEAT_LOST}:{host.host_id}:{host.last_heartbeat}"
            detail = {"instance": host.instance, "heartbeat_age_s": round(age_s, 1)}
            alerts.append(Alert(AlertKind.HEARTBEAT_LOST, key, host.host_id, detail))
    return alerts


def token_alerts(expiry: Mapping[str, date], *, today: date, warn_within_days: int) -> list[Alert]:
    """HF tokens expired or expiring within the warning window (TECH-DESIGN 6.5 rule)."""
    alerts: list[Alert] = []
    for token_ref, expires_at in sorted(expiry.items()):
        report = check_token_expiry(
            expires_at=expires_at,
            today=today,
            batch_end=today,
            warn_within_days=warn_within_days,
        )
        if report.ok and not report.warning:
            continue
        key = f"{AlertKind.HF_TOKEN_EXPIRING}:{token_ref}:{expires_at.isoformat()}"
        detail = {"days_remaining": report.days_remaining, "reason": report.reason}
        alerts.append(Alert(AlertKind.HF_TOKEN_EXPIRING, key, token_ref, detail))
    return alerts


class AlertLog:
    """Appends alerts to the ``control`` stream, each deduplication key once."""

    def __init__(self, events: EventStore, *, clock: Clock, actor: str) -> None:
        self._events = events
        self._clock = clock
        self._actor = actor
        self._seen: set[str] = set()

    async def load(self) -> None:
        """Re-read the raised keys; a new leader calls this before raising anything."""
        self._seen = {alert.key for alert in alerts_in(await self._events.read(ALERT_STREAM))}

    async def raise_alert(self, alert: Alert) -> bool:
        """Record ``alert`` unless its key was raised before; True when it was recorded."""
        if alert.key in self._seen:
            return False
        await self._append(
            EventType.ALERT_RAISED,
            {
                "alert": str(alert.kind),
                "key": alert.key,
                "subject": alert.subject,
                "detail": dict(alert.detail),
            },
        )
        self._seen.add(alert.key)
        return True

    async def endpoint_idle(self, idle: IdleSpinAlert) -> None:
        """Endpoint manager hook: a WARM endpoint billed without traffic (FR-MOD-06.4)."""
        key = f"{AlertKind.ENDPOINT_IDLE}:{idle.endpoint_id}:{int(self._clock.now())}"
        detail = {"idle_s": round(idle.idle_s, 1)}
        await self.raise_alert(Alert(AlertKind.ENDPOINT_IDLE, key, idle.endpoint_id, detail))

    async def record(self, payload: Mapping[str, Any]) -> None:
        """Append one service incident (a failed duty) to the ``control`` stream."""
        await self._append(EventType.INCIDENT_OPENED, payload)

    async def _append(self, event_type: EventType, payload: Mapping[str, Any]) -> None:
        now = self._clock.now()
        await self._events.append(
            EventEnvelope(
                event_id=new_event_id(clock=lambda: now),
                ts=iso_utc(now),
                batch_id=ALERT_STREAM,
                type=event_type,
                actor=self._actor,
                payload=dict(payload),
            )
        )
