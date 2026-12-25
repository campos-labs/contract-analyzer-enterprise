CREATE TABLE cae_domain.redlines (
    run_id uuid PRIMARY KEY REFERENCES cae_domain.focal_runs(id),
    requested_by uuid NOT NULL REFERENCES cae_domain.users(id),
    idempotency_key uuid NOT NULL,
    manifest jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
