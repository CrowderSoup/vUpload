-- Batch claims return R2 keys and can hide ready rows before their objects are deleted.
ALTER TABLE file_locks ADD COLUMN file_key TEXT NOT NULL DEFAULT '';
ALTER TABLE file_locks ADD COLUMN mark_pending INTEGER NOT NULL DEFAULT 0 CHECK (mark_pending IN (0, 1));
CREATE INDEX file_locks_token ON file_locks (token);
CREATE TRIGGER file_locks_mark_pending AFTER INSERT ON file_locks
WHEN NEW.mark_pending = 1
BEGIN
  UPDATE files SET status = 'pending' WHERE id = NEW.file_id AND status = 'ready';
END;
