CREATE TABLE cae_domain.review_provider_calls (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES cae_domain.focal_runs(id),
    stage text NOT NULL CHECK (length(stage) BETWEEN 1 AND 160),
    policy_ids uuid[] NOT NULL,
    worker_id bigint NOT NULL,
    job_attempt integer NOT NULL CHECK (job_attempt >= 0),
    reserved_input_tokens bigint NOT NULL CHECK (reserved_input_tokens >= 0),
    reserved_output_tokens bigint NOT NULL CHECK (reserved_output_tokens > 0),
    reserved_milliseconds bigint NOT NULL CHECK (reserved_milliseconds > 0),
    input_tokens bigint CHECK (input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens >= 0),
    milliseconds bigint CHECK (milliseconds >= 0),
    reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    result jsonb CHECK (result IS NULL OR (
        completed_at IS NOT NULL AND jsonb_typeof(result) = 'object'
    ))
);

CREATE INDEX review_provider_calls_by_run
    ON cae_domain.review_provider_calls(run_id, stage);
