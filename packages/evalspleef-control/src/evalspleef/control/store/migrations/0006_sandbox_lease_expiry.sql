-- When an extended sandbox lease's lifetime ends: set when a manually interrupted trial holds its
-- sandbox past its first lifetime (sandbox.extended), empty for every other lease. The reapers of
-- every process read it, so an extended sandbox is not taken for an orphan.

ALTER TABLE sandbox_lease ADD COLUMN expires_at TEXT;
