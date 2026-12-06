-- The persisted hostd registry (TECH-DESIGN 7.5): when a host registered and what it reported
-- at registration (machine, OS, its providers and their capabilities) as a JSON document,
-- and the mode an operator requested ('draining' after `spleef hosts drain`, else empty).
-- Rows written before this migration keep empty values until their host registers again.

ALTER TABLE host ADD COLUMN registered_at TEXT NOT NULL DEFAULT '';
ALTER TABLE host ADD COLUMN info TEXT NOT NULL DEFAULT '{}';
ALTER TABLE host ADD COLUMN requested_mode TEXT NOT NULL DEFAULT '';
