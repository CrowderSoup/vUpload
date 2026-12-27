-- vUpload on D1: apps (keys hashed with SHA-256 hex) and files (one row per object <app>/<id>).
CREATE TABLE apps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  key_hash TEXT NOT NULL UNIQUE,
  max_file_bytes INTEGER NOT NULL CHECK (max_file_bytes > 0),
  max_owner_bytes INTEGER NOT NULL CHECK (max_owner_bytes > 0),
  allowed_types TEXT NOT NULL CHECK (json_valid(allowed_types)),
  created_at TEXT NOT NULL,
  key_rotated_at TEXT NOT NULL
);

CREATE TABLE files (
  id TEXT PRIMARY KEY,
  app_id INTEGER NOT NULL REFERENCES apps(id),
  owner TEXT NOT NULL,
  filename TEXT NOT NULL,
  content_type TEXT NOT NULL,
  size INTEGER NOT NULL CHECK (size >= 0),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready')),
  created_at TEXT NOT NULL,
  completed_at TEXT
);
CREATE INDEX files_app_owner ON files (app_id, owner);
CREATE INDEX files_pending_created ON files (created_at) WHERE status = 'pending';
