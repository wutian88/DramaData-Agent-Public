BEGIN;

CREATE SCHEMA IF NOT EXISTS app_state;
REVOKE ALL ON SCHEMA app_state FROM PUBLIC;

CREATE TABLE IF NOT EXISTS app_state.sessions (
    id text PRIMARY KEY,
    owner text NOT NULL,
    plan jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated timestamptz NOT NULL,
    UNIQUE (id, owner)
);

CREATE TABLE IF NOT EXISTS app_state.requests (
    id text PRIMARY KEY,
    session_id text NOT NULL,
    owner text NOT NULL,
    status text NOT NULL CHECK (status IN (
        'running', 'succeeded', 'partial_success', 'empty', 'clarified',
        'refused', 'timed_out', 'dependency_unavailable', 'failed', 'outcome_unknown'
    )),
    created_at timestamptz NOT NULL,
    lease_until timestamptz NOT NULL,
    completed_at timestamptz,
    CHECK ((status = 'running') = (completed_at IS NULL)),
    FOREIGN KEY (session_id, owner) REFERENCES app_state.sessions (id, owner),
    UNIQUE (id, owner)
);

CREATE INDEX IF NOT EXISTS app_requests_running_lease
    ON app_state.requests (lease_until) WHERE status = 'running';

CREATE UNIQUE INDEX IF NOT EXISTS app_requests_running_session
    ON app_state.requests (session_id) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS app_state.traces (
    id text PRIMARY KEY,
    owner text NOT NULL,
    payload jsonb NOT NULL,
    created timestamptz NOT NULL,
    FOREIGN KEY (id, owner) REFERENCES app_state.requests (id, owner)
);

CREATE INDEX IF NOT EXISTS app_traces_owner_recent
    ON app_state.traces (owner, created DESC, id DESC);

CREATE TABLE IF NOT EXISTS app_state.hitl_cases (
    case_id text PRIMARY KEY,
    owner text NOT NULL,
    operation text NOT NULL,
    idempotency_key text NOT NULL,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status = 'pending'),
    reason_code text NOT NULL,
    route text NOT NULL,
    metric text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (owner, operation, idempotency_key)
);

CREATE TABLE IF NOT EXISTS app_state.hitl_events (
    case_id text NOT NULL REFERENCES app_state.hitl_cases (case_id),
    event_no integer NOT NULL CHECK (event_no > 0),
    event_type text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (case_id, event_no)
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'drama_app_runtime') THEN
        CREATE ROLE drama_app_runtime NOLOGIN;
    END IF;
END
$$;

DO $$
BEGIN
    EXECUTE format('REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO drama_app_runtime', current_database());
END
$$;

GRANT USAGE ON SCHEMA app_state TO drama_app_runtime;
GRANT SELECT, INSERT, UPDATE ON app_state.sessions, app_state.requests TO drama_app_runtime;
GRANT SELECT, INSERT ON app_state.traces, app_state.hitl_cases TO drama_app_runtime;
GRANT INSERT ON app_state.hitl_events TO drama_app_runtime;

COMMIT;
