-- Going back starts by closing the new app: opened_at stays, closed_at makes /v1 answer 503 again
-- and stops sweep/export jobs while leaving the fact that this database was opened on record.
ALTER TABLE move_guard ADD COLUMN closed_at TEXT;
