CREATE SCHEMA IF NOT EXISTS cae_domain;

CREATE TABLE cae_domain.users (
    id uuid PRIMARY KEY,
    username text NOT NULL UNIQUE CHECK (
        username ~ '^[a-z0-9][a-z0-9._-]{2,63}$'
    ),
    password_digest bytea NOT NULL CHECK (octet_length(password_digest) = 48),
    active boolean NOT NULL DEFAULT true
);

CREATE TABLE cae_domain.sessions (
    token_digest bytea PRIMARY KEY CHECK (octet_length(token_digest) = 32),
    user_id uuid NOT NULL REFERENCES cae_domain.users (id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);

CREATE INDEX sessions_expiry_idx ON cae_domain.sessions (expires_at);
CREATE INDEX sessions_user_idx ON cae_domain.sessions (user_id);

CREATE TABLE cae_domain.login_limits (
    bucket bytea PRIMARY KEY CHECK (octet_length(bucket) = 32),
    attempts integer NOT NULL CHECK (attempts > 0),
    expires_at timestamptz NOT NULL
);

CREATE INDEX login_limits_expiry_idx ON cae_domain.login_limits (expires_at);
