ALTER TABLE cae_domain.focal_runs ALTER COLUMN policy_id DROP NOT NULL;
ALTER TABLE cae_domain.focal_policies
    ADD COLUMN rule_key text,
    ADD COLUMN precedence integer NOT NULL DEFAULT 0,
    ADD COLUMN applicable_term text,
    ADD COLUMN decision_authority text NOT NULL DEFAULT 'revisor',
    ADD COLUMN check_definition jsonb;
