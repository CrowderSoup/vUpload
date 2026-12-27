-- Short row claims for object-vs-row operations that D1 cannot hold in one transaction across R2.
CREATE TABLE file_locks (
  file_id TEXT PRIMARY KEY,
  token TEXT NOT NULL,
  until INTEGER NOT NULL
);
CREATE INDEX file_locks_until ON file_locks (until);
-- Removing a file row always drops its lock.
CREATE TRIGGER files_delete_lock AFTER DELETE ON files
BEGIN
  DELETE FROM file_locks WHERE file_id = OLD.id;
END;
