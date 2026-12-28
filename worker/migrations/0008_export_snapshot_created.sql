-- When a snapshot row was written, so a cut-off export's rows are cleaned after a day, not kept forever.
ALTER TABLE export_snapshot_rows ADD COLUMN created_at TEXT NOT NULL DEFAULT '';
