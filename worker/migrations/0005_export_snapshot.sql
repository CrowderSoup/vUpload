-- Nightly export snapshots: a single INSERT copies apps, files and the apps sequence at one
-- SQLite statement/snapshot; pieces are written from these rows so later writes cannot leak in.
CREATE TABLE export_snapshot_rows (
  run TEXT NOT NULL,
  tbl TEXT NOT NULL,
  ord INTEGER NOT NULL,
  row_json TEXT NOT NULL,
  PRIMARY KEY (run, tbl, ord)
);
