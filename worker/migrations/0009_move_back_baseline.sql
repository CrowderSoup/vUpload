-- Short digests of the old Postgres apps/files rows, so back.mjs can refuse old-side
-- additions, changes and deletions before writing anything. The meta row is written last and
-- checked with the row count, so a half-written baseline is never taken as a whole one.
CREATE TABLE move_back_baseline (
  state TEXT NOT NULL CHECK (state IN ('complete', 'pending')),
  kind TEXT NOT NULL CHECK (kind IN ('apps', 'files')),
  pk TEXT NOT NULL,
  row_no INTEGER NOT NULL,
  digest TEXT NOT NULL,
  PRIMARY KEY (state, kind, pk)
);
CREATE TABLE move_back_baseline_meta (
  state TEXT PRIMARY KEY CHECK (state IN ('complete', 'pending')),
  rows INTEGER NOT NULL,
  checksum TEXT NOT NULL
);
