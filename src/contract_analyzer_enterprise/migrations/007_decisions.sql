CREATE TABLE cae_domain.workspace_approvers (
    workspace_id uuid NOT NULL REFERENCES cae_domain.workspaces(id),
    user_id uuid NOT NULL REFERENCES cae_domain.users(id),
    PRIMARY KEY (workspace_id, user_id)
);

ALTER TABLE cae_domain.focal_runs
    ADD COLUMN continuity_job_id bigint UNIQUE,
    ADD COLUMN continuity_status text
        CHECK (continuity_status IN ('waiting', 'resuming', 'completed')),
    ADD COLUMN review_digest text,
    ADD CHECK ((continuity_status IS NULL) = (review_digest IS NULL)),
    ADD CHECK ((continuity_job_id IS NULL) =
               (continuity_status IS NULL OR continuity_status = 'waiting'));

CREATE TABLE cae_domain.human_decisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES cae_domain.focal_runs(id),
    policy_id uuid NOT NULL REFERENCES cae_domain.focal_policies(id),
    actor_id uuid NOT NULL REFERENCES cae_domain.users(id),
    username text NOT NULL,
    role text NOT NULL CHECK (role IN ('reviewer', 'approver')),
    action text NOT NULL CHECK (action IN (
        'acknowledge', 'dismiss', 'grant_exception',
        'approve_change', 'reject_change'
    )),
    target text NOT NULL CHECK (target IN ('finding', 'proposal')),
    digest text NOT NULL,
    justification text NOT NULL CHECK (length(justification) BETWEEN 1 AND 1500),
    idempotency_key uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (run_id, policy_id, target),
    UNIQUE (run_id, idempotency_key)
);
