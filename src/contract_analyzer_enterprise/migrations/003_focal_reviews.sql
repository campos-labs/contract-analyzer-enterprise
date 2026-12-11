CREATE TABLE cae_domain.focal_policies (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES cae_domain.workspaces(id),
    author_id uuid NOT NULL REFERENCES cae_domain.users(id),
    title text NOT NULL,
    instruction text NOT NULL,
    source_text text NOT NULL,
    valid_from date NOT NULL,
    valid_until date CHECK (valid_until > valid_from),
    publisher_id uuid REFERENCES cae_domain.users(id),
    published_at timestamptz,
    withdrawn_at timestamptz,
    CHECK (publisher_id IS DISTINCT FROM author_id),
    CHECK ((publisher_id IS NULL) = (published_at IS NULL))
);

CREATE TABLE cae_domain.focal_runs (
    id uuid PRIMARY KEY,
    inspection_id uuid NOT NULL REFERENCES cae_domain.inspections(id),
    requested_by uuid NOT NULL REFERENCES cae_domain.users(id),
    policy_id uuid NOT NULL REFERENCES cae_domain.focal_policies(id),
    job_id bigint NOT NULL UNIQUE,
    idempotency_key uuid NOT NULL,
    scope jsonb NOT NULL,
    snapshot jsonb NOT NULL,
    provider_attempts integer NOT NULL DEFAULT 0 CHECK (provider_attempts >= 0),
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (inspection_id, idempotency_key)
);
