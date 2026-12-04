"""Resident control-plane service (PLAN D11, TECH-DESIGN 16.1): the process that owns time.

:class:`ResidentService` runs the scheduled :class:`Duties` (projection of batch lifecycle
events, orphan reaping, manual-pause expiry, ticket expiry, endpoint refresh, health loop,
alerts) under a single-leader :class:`LeaderLease`; :func:`batch_metrics` computes NFR-04/06
throughput and start latency from a batch's events.
"""

from .alerts import ALERT_STREAM, Alert, AlertKind, AlertLog, alerts_in
from .duties import Duties, DutyConfig, ServiceStores
from .leader import LeaderLease
from .metrics import BatchMetrics, Percentiles, batch_metrics
from .resident import Duty, ResidentService

__all__ = [
    "ALERT_STREAM",
    "Alert",
    "AlertKind",
    "AlertLog",
    "BatchMetrics",
    "Duties",
    "Duty",
    "DutyConfig",
    "LeaderLease",
    "Percentiles",
    "ResidentService",
    "ServiceStores",
    "alerts_in",
    "batch_metrics",
]
