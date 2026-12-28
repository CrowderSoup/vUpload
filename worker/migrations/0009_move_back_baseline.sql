-- Snapshot of the old Postgres apps/files rows written by load.mjs and renewed by a way back,
-- so back.mjs can refuse old-side additions, changes and deletions before writing anything.
CREATE TABLE move_back_baseline (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  snapshot TEXT NOT NULL
);
