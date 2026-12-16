-- Stage 1 DAU Pilot PostgreSQL initialization (schema, RBAC, views, lease functions).
-- Executed on fresh database initialization as superuser dau_admin.

CREATE ROLE dau_publisher LOGIN PASSWORD 'stage1_pub_pw_local';
CREATE ROLE dau_reader LOGIN PASSWORD 'stage1_read_pw_local';
CREATE ROLE dau_app_state LOGIN PASSWORD 'stage1_app_pw_local';

ALTER ROLE dau_reader SET timezone = 'UTC';
ALTER ROLE dau_publisher SET timezone = 'UTC';

CREATE SCHEMA dau_biz AUTHORIZATION dau_publisher;
CREATE SCHEMA app_state_reserved AUTHORIZATION dau_app_state;

-- Create all dau_biz objects as dau_publisher so views and SECURITY DEFINER
-- functions execute with dau_publisher privileges rather than superuser.
SET ROLE dau_publisher;

CREATE TABLE dau_biz.dwd_users (
    batch_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    install_date DATE NOT NULL,
    install_channel_id TEXT,
    install_campaign_id TEXT,
    region TEXT,
    PRIMARY KEY (batch_id, user_id)
);

CREATE TABLE dau_biz.dwd_activity (
    batch_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    dt DATE NOT NULL,
    drama_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('play', 'complete', 'unlock')),
    ingest_time TEXT NOT NULL,
    PRIMARY KEY (batch_id, event_id)
);

CREATE INDEX idx_dwd_activity_batch_dt ON dau_biz.dwd_activity (batch_id, dt);
CREATE INDEX idx_dwd_activity_batch_user ON dau_biz.dwd_activity (batch_id, user_id);

CREATE TABLE dau_biz.pg_batch_manifest (
    batch_id TEXT PRIMARY KEY,
    source_snapshot_version TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    data_as_of DATE NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('staging', 'validated', 'published', 'failed', 'rolled_back', 'retired')
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    reconcile_report JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE dau_biz.pg_active_pointer (
    pointer_name TEXT PRIMARY KEY,
    active_batch_id TEXT,
    previous_batch_id TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT NOT NULL
);

INSERT INTO dau_biz.pg_active_pointer (pointer_name, active_batch_id, previous_batch_id, updated_by)
VALUES ('dau_business_pg', NULL, NULL, 'stage1_init');

CREATE TABLE dau_biz.pg_publish_events (
    event_id BIGSERIAL PRIMARY KEY,
    pointer_name TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (
        event_type IN ('promote', 'rollback', 'fail_validation', 'gc')
    ),
    from_batch_id TEXT,
    to_batch_id TEXT,
    actor TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE dau_biz.pg_inflight_leases (
    lease_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    owner TEXT NOT NULL
);

CREATE VIEW dau_biz.v_published_dwd_users AS
SELECT
    u.batch_id,
    u.user_id,
    u.install_date,
    u.install_channel_id,
    u.install_campaign_id,
    u.region
FROM dau_biz.dwd_users u
WHERE EXISTS (
    SELECT 1
    FROM dau_biz.pg_batch_manifest m
    WHERE m.batch_id = u.batch_id
      AND m.status IN ('published', 'rolled_back')
);

CREATE VIEW dau_biz.v_published_dwd_activity AS
SELECT
    a.batch_id,
    a.event_id,
    a.user_id,
    a.dt,
    a.drama_id,
    a.event_type,
    a.ingest_time
FROM dau_biz.dwd_activity a
WHERE EXISTS (
    SELECT 1
    FROM dau_biz.pg_batch_manifest m
    WHERE m.batch_id = a.batch_id
      AND m.status IN ('published', 'rolled_back')
);

CREATE VIEW dau_biz.v_active_dau_pointer AS
SELECT
    p.pointer_name,
    p.active_batch_id,
    p.previous_batch_id,
    m.data_as_of,
    m.source_snapshot_version,
    m.schema_version,
    p.updated_at
FROM dau_biz.pg_active_pointer p
LEFT JOIN dau_biz.pg_batch_manifest m
    ON p.active_batch_id = m.batch_id;

CREATE FUNCTION dau_biz.acquire_dau_lease(
    p_ttl_seconds INT DEFAULT 60,
    p_owner TEXT DEFAULT NULL
)
RETURNS TABLE(
    lease_id TEXT,
    batch_id TEXT,
    data_as_of DATE,
    source_snapshot_version TEXT,
    schema_version TEXT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = dau_biz, pg_catalog, pg_temp
AS $$
DECLARE
    v_lease_id TEXT;
    v_batch_id TEXT;
    v_data_as_of DATE;
    v_snapshot_version TEXT;
    v_schema_version TEXT;
BEGIN
    IF p_ttl_seconds IS NULL OR p_ttl_seconds <= 0 OR p_ttl_seconds > 3600 THEN
        RAISE EXCEPTION 'Lease TTL must be between 1 and 3600 seconds, got %', p_ttl_seconds
            USING ERRCODE = 'P0001';
    END IF;

    SELECT p.active_batch_id, m.data_as_of, m.source_snapshot_version, m.schema_version
    INTO v_batch_id, v_data_as_of, v_snapshot_version, v_schema_version
    FROM dau_biz.pg_active_pointer p
    LEFT JOIN dau_biz.pg_batch_manifest m
        ON m.batch_id = p.active_batch_id
    WHERE p.pointer_name = 'dau_business_pg'
    FOR SHARE OF p;

    IF v_batch_id IS NULL THEN
        RAISE EXCEPTION 'No active DAU batch published for pointer dau_business_pg'
            USING ERRCODE = 'P0001';
    END IF;

    v_lease_id := md5(gen_random_uuid()::text || clock_timestamp()::text);

    INSERT INTO dau_biz.pg_inflight_leases (lease_id, batch_id, acquired_at, expires_at, owner)
    VALUES (
        v_lease_id,
        v_batch_id,
        now(),
        now() + make_interval(secs => p_ttl_seconds),
        session_user
    );

    lease_id := v_lease_id;
    batch_id := v_batch_id;
    data_as_of := v_data_as_of;
    source_snapshot_version := v_snapshot_version;
    schema_version := v_schema_version;
    RETURN NEXT;
END;
$$;

CREATE FUNCTION dau_biz.release_dau_lease(p_lease_id TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = dau_biz, pg_catalog, pg_temp
AS $$
BEGIN
    DELETE FROM dau_biz.pg_inflight_leases l
    WHERE l.lease_id = p_lease_id
      AND (session_user = 'dau_publisher' OR l.owner = session_user);
    RETURN FOUND;
END;
$$;

RESET ROLE;

-- Least-privilege RBAC enforcement
REVOKE ALL ON DATABASE dau_pilot FROM PUBLIC;
GRANT CONNECT ON DATABASE dau_pilot TO dau_publisher, dau_reader, dau_app_state;

REVOKE ALL ON SCHEMA public, dau_biz, app_state_reserved FROM PUBLIC;

REVOKE ALL ON SCHEMA dau_biz FROM dau_app_state;
REVOKE ALL ON ALL TABLES IN SCHEMA dau_biz FROM PUBLIC, dau_reader, dau_app_state;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA dau_biz FROM PUBLIC, dau_reader, dau_app_state;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA dau_biz FROM PUBLIC, dau_reader, dau_app_state;

GRANT USAGE ON SCHEMA dau_biz TO dau_reader;
GRANT SELECT ON dau_biz.v_published_dwd_users, dau_biz.v_published_dwd_activity, dau_biz.v_active_dau_pointer TO dau_reader;

REVOKE ALL ON FUNCTION dau_biz.acquire_dau_lease(INT, TEXT), dau_biz.release_dau_lease(TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION dau_biz.acquire_dau_lease(INT, TEXT), dau_biz.release_dau_lease(TEXT) TO dau_reader, dau_publisher;

REVOKE ALL ON SCHEMA app_state_reserved FROM dau_reader, dau_publisher;
GRANT USAGE, CREATE ON SCHEMA app_state_reserved TO dau_app_state;
