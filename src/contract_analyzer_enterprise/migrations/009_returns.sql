CREATE TABLE cae_domain.negotiation_returns (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES cae_domain.workspaces(id),
    run_id uuid NOT NULL REFERENCES cae_domain.redlines(run_id),
    received_by uuid NOT NULL REFERENCES cae_domain.users(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    idempotency_key uuid NOT NULL,
    fingerprint text NOT NULL,
    UNIQUE (workspace_id, idempotency_key)
);

CREATE TABLE cae_domain.return_files (
    return_id uuid NOT NULL REFERENCES cae_domain.negotiation_returns(id),
    position smallint NOT NULL CHECK (position BETWEEN 0 AND 8),
    annex_number smallint CHECK (annex_number BETWEEN 1 AND 8),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    byte_size integer NOT NULL CHECK (byte_size BETWEEN 1 AND 33554432),
    PRIMARY KEY (return_id, position),
    CHECK ((position = 0) = (annex_number IS NULL)),
    UNIQUE (return_id, annex_number)
);

CREATE INDEX return_files_sha256_idx ON cae_domain.return_files (sha256);

CREATE TABLE cae_domain.return_adoptions (
    return_id uuid PRIMARY KEY REFERENCES cae_domain.negotiation_returns(id),
    inspection_id uuid NOT NULL UNIQUE REFERENCES cae_domain.inspections(id),
    adopted_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
