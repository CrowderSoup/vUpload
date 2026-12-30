-- A row means the new vUpload Worker has already served an app request; move/load tools refuse after that.
CREATE TABLE move_guard (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  opened_at TEXT NOT NULL
);
