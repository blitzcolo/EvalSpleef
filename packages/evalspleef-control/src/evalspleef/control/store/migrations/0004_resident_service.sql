-- Tables of the resident control-plane service (PLAN D11).
--
-- batch_state is the projection of the batch lifecycle events (PRD appendix B.1 and B.8);
-- the event log stays authoritative and the service rebuilds this table from it.
-- service_lease is the single-leader guard: one row per guarded role, taken over only once
-- its expiry has passed. Times are epoch seconds so expiry compares numerically on both
-- backends.

CREATE TABLE batch_state (
    batch_id TEXT NOT NULL PRIMARY KEY,
    state TEXT NOT NULL,
    endpoint_ids TEXT NOT NULL,
    last_seq INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE service_lease (
    name TEXT NOT NULL PRIMARY KEY,
    holder TEXT NOT NULL,
    acquired_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL
);
