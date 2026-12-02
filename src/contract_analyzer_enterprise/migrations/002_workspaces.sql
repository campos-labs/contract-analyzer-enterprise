CREATE TABLE cae_domain.workspaces (
    id uuid PRIMARY KEY,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    owner_id uuid NOT NULL REFERENCES cae_domain.users(id),
    current_version integer NOT NULL DEFAULT 0 CHECK (current_version >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX workspaces_owner_idx ON cae_domain.workspaces
    (owner_id, created_at DESC, id);

CREATE TABLE cae_domain.inspections (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES cae_domain.workspaces(id),
    requested_by uuid NOT NULL REFERENCES cae_domain.users(id),
    version integer NOT NULL CHECK (version > 0),
    idempotency_key uuid NOT NULL,
    input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
    job_id bigint NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    report jsonb,
    UNIQUE (workspace_id, version),
    UNIQUE (workspace_id, idempotency_key),
    CHECK ((completed_at IS NULL) = (report IS NULL))
);

CREATE TABLE cae_domain.document_revisions (
    id uuid PRIMARY KEY,
    inspection_id uuid NOT NULL REFERENCES cae_domain.inspections(id),
    position smallint NOT NULL CHECK (position BETWEEN 0 AND 8),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    byte_size integer NOT NULL CHECK (byte_size BETWEEN 1 AND 33554432),
    UNIQUE (inspection_id, position)
);
