-- Apps call vUpload with their own key. Limits and the type allowlist are per app.
CREATE TABLE apps (
    id              bigserial PRIMARY KEY,
    name            text NOT NULL UNIQUE CHECK (name ~ '^[a-z][a-z0-9-]{1,30}$'),
    key_hash        bytea NOT NULL UNIQUE, -- sha256 of the key; the key itself is never stored
    max_file_bytes  bigint NOT NULL CHECK (max_file_bytes > 0),
    max_owner_bytes bigint NOT NULL CHECK (max_owner_bytes > 0),
    allowed_types   text[] NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    key_rotated_at  timestamptz NOT NULL DEFAULT now()
);

-- One row per object at <app>/<id>. Pending rows reserve their size against
-- the owner's limit until they complete or the sweeper removes them.
CREATE TABLE files (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    app_id       bigint NOT NULL REFERENCES apps (id),
    owner        text NOT NULL,
    filename     text NOT NULL,
    content_type text NOT NULL,
    size         bigint NOT NULL CHECK (size >= 0),
    status       text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE INDEX files_app_owner ON files (app_id, owner);
CREATE INDEX files_pending_created ON files (created_at) WHERE status = 'pending';
