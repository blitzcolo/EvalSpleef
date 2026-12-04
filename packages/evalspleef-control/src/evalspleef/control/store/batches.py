"""The ``batch_state`` table: the persisted projection of batch lifecycle events (PRD B.1).

The event log is authoritative; the resident service folds each batch's events
(:func:`evalspleef.control.batch.lifecycle.fold_batch_state`) and stores the result here so
the service, after a restart, and the CLI read the lifecycle without replaying the log.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .db import Database

__all__ = ["BatchStateRepository", "BatchStateRow"]


@dataclass(frozen=True)
class BatchStateRow:
    batch_id: str
    state: str
    endpoint_ids: tuple[str, ...]
    """Endpoints the batch references, recorded by its move into Running."""
    last_seq: int
    """Sequence of the last event folded into this row."""
    updated_at: str


def _row(raw: dict[str, Any]) -> BatchStateRow:
    return BatchStateRow(
        batch_id=str(raw["batch_id"]),
        state=str(raw["state"]),
        endpoint_ids=tuple(json.loads(str(raw["endpoint_ids"]))),
        last_seq=int(raw["last_seq"]),
        updated_at=str(raw["updated_at"]),
    )


class BatchStateRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, row: BatchStateRow) -> None:
        await self._db.execute(
            "INSERT INTO batch_state (batch_id, state, endpoint_ids, last_seq, updated_at) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (batch_id) DO UPDATE SET "
            "state = excluded.state, endpoint_ids = excluded.endpoint_ids, "
            "last_seq = excluded.last_seq, updated_at = excluded.updated_at",
            (
                row.batch_id,
                row.state,
                json.dumps(list(row.endpoint_ids)),
                row.last_seq,
                row.updated_at,
            ),
        )

    async def get(self, batch_id: str) -> BatchStateRow | None:
        raw = await self._db.fetch_one("SELECT * FROM batch_state WHERE batch_id = %s", (batch_id,))
        return _row(raw) if raw is not None else None

    async def list_all(self) -> list[BatchStateRow]:
        return [
            _row(raw) for raw in await self._db.fetch("SELECT * FROM batch_state ORDER BY batch_id")
        ]
