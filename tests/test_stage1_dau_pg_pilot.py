"""Stage 1 DAU PostgreSQL isolated pilot acceptance test suite."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

import duckdb
from fastapi.testclient import TestClient
import pytest

import agent.api as api_mod
from agent.auth import Principal
from agent.workflows import default_registry, run_dau_workflow
from warehouse.engine import Warehouse
from warehouse.pg_dau import (
    CasConflictError,
    FrozenDwdSnapshot,
    PgDauConfig,
    PgDauPublisher,
    PgDauWarehouse,
    ValidationReconciliationError,
    build_snapshot_from_rows,
    load_frozen_dwd_snapshot,
    reconcile_pg_batch_with_duckdb,
)
from warehouse.pg_wire import PgError, PgWireConnection, sql_literal

pytestmark = pytest.mark.skipif(
    os.getenv('STAGE1_DAU_PG_PILOT') != '1',
    reason='Stage 1 isolated PG pilot requires STAGE1_DAU_PG_PILOT=1',
)

ROOT = Path(__file__).resolve().parents[1]
FROZEN_DUCKDB_PATH = ROOT / 'data' / 'warehouse' / 'snapshots' / 'v8b4185f385cf48b6974542f533716f50.duckdb'
FROZEN_SNAPSHOT_VERSION = 'v8b4185f385cf48b6974542f533716f50'
REGISTRY_SQLITE_PATH = ROOT / 'data' / 'warehouse' / 'registry.sqlite'

PG_HOST = os.getenv('STAGE1_DAU_PG_HOST', '127.0.0.1')
PG_PORT = int(os.getenv('STAGE1_DAU_PG_PORT', '55432'))
PG_DB = os.getenv('STAGE1_DAU_PG_DB', 'dau_pilot')

PG_ADMIN_USER = os.getenv('STAGE1_DAU_PG_ADMIN_USER', 'dau_admin')
PG_ADMIN_PASSWORD = os.getenv('STAGE1_DAU_PG_ADMIN_PASSWORD', '')
PG_PUB_USER = os.getenv('STAGE1_DAU_PG_PUB_USER', 'dau_publisher')
PG_PUB_PASSWORD = os.getenv('STAGE1_DAU_PG_PUB_PASSWORD', 'stage1_pub_pw_local')
PG_READ_USER = os.getenv('STAGE1_DAU_PG_READ_USER', 'dau_reader')
PG_READ_PASSWORD = os.getenv('STAGE1_DAU_PG_READ_PASSWORD', 'stage1_read_pw_local')
PG_APP_USER = os.getenv('STAGE1_DAU_PG_APP_USER', 'dau_app_state')
PG_APP_PASSWORD = os.getenv('STAGE1_DAU_PG_APP_PASSWORD', 'stage1_app_pw_local')

_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _assert_only_metadata_status_sqls(executed_sqls: list[str]) -> None:
    """Strictly verify only UTC session init and v_active_dau_pointer metadata reads occurred."""
    assert len(executed_sqls) >= 1
    for raw_sql in executed_sqls:
        s = raw_sql.strip()
        if s == "SET TIME ZONE 'UTC'":
            continue
        assert s.startswith('SELECT ') and s.endswith("FROM dau_biz.v_active_dau_pointer WHERE pointer_name = 'dau_business_pg'"), (
            f'Unexpected SQL executed on refused/rejected path: {raw_sql!r}'
        )


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _make_pg_config() -> PgDauConfig:
    sig = inspect.signature(PgDauConfig)
    candidates = {
        'host': PG_HOST,
        'port': PG_PORT,
        'database': PG_DB,
        'publisher_user': PG_PUB_USER,
        'publisher_password': PG_PUB_PASSWORD,
        'reader_user': PG_READ_USER,
        'reader_password': PG_READ_PASSWORD,
    }
    kwargs = {k: v for k, v in candidates.items() if k in sig.parameters}
    return PgDauConfig(**kwargs)


@contextmanager
def _pg_conn(user: str, password: str, *, timezone_name: str | None = 'UTC'):
    conn = PgWireConnection.connect(
        host=PG_HOST,
        port=PG_PORT,
        database=PG_DB,
        user=user,
        password=password,
        timezone=timezone_name,
    )
    try:
        yield conn
    finally:
        conn.close()


def _attr_or_key(obj: object, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _lease_id(lease: object) -> str:
    if isinstance(lease, str):
        return lease
    val = _attr_or_key(lease, 'lease_id')
    if not val:
        raise AssertionError(f'Unable to extract lease_id from {lease!r}')
    return str(val)


def _lease_batch_id(lease: object) -> str | None:
    if isinstance(lease, str):
        return None
    val = _attr_or_key(lease, 'batch_id')
    return str(val) if val is not None else None


def _rollback_cas(publisher: PgDauPublisher, expected_current_batch_id: str | None = None):
    sig = inspect.signature(publisher.rollback_cas)
    params = sig.parameters
    if 'expected_current_batch_id' in params:
        return publisher.rollback_cas(expected_current_batch_id=expected_current_batch_id)
    if 'expected_batch_id' in params:
        return publisher.rollback_cas(expected_batch_id=expected_current_batch_id)
    if 'expected_old_batch_id' in params:
        return publisher.rollback_cas(expected_old_batch_id=expected_current_batch_id)
    if len(params) >= 1 and expected_current_batch_id is not None:
        return publisher.rollback_cas(expected_current_batch_id)
    return publisher.rollback_cas()


def _build_snapshot(users: list[dict], activity: list[dict], source_snapshot_version: str, data_as_of: str | None = None) -> FrozenDwdSnapshot:
    sig = inspect.signature(build_snapshot_from_rows)
    kwargs = {}
    if 'data_as_of' in sig.parameters and data_as_of is not None:
        kwargs['data_as_of'] = data_as_of
    return build_snapshot_from_rows(users, activity, source_snapshot_version, **kwargs)


def _active_batch_id(conn: PgWireConnection | None = None) -> str | None:
    sql = "SELECT active_batch_id FROM dau_biz.v_active_dau_pointer WHERE pointer_name = 'dau_business_pg'"
    if conn is not None:
        rows = conn.query(sql)
    else:
        with _pg_conn(PG_READ_USER, PG_READ_PASSWORD) as reader:
            rows = reader.query(sql)
    return rows[0]['active_batch_id'] if rows else None


def _publish_snapshot(publisher: PgDauPublisher, snapshot: FrozenDwdSnapshot, batch_id: str) -> str:
    staged_batch_id, report = publisher.stage_and_validate(snapshot, batch_id=batch_id)
    assert staged_batch_id == batch_id
    assert report['passed'] is True, report
    expected_old = _active_batch_id()
    publisher.promote_cas(batch_id, expected_old_batch_id=expected_old)
    return batch_id


def _make_readonly_duckdb_warehouse(tmp_path: Path, duckdb_path: Path, *, version: str, data_as_of: str) -> Warehouse:
    """Create a temporary Warehouse registry pointing strictly read-only at duckdb_path."""
    wh_root = tmp_path / f'duck_ro_{uuid.uuid4().hex[:8]}'
    wh = Warehouse(wh_root, storage='local')
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(wh_root / 'registry.sqlite', timeout=30) as con:
        con.execute(
            'INSERT INTO snapshots (version, batch_id, storage, path, data_as_of, status, created_at, report) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (version, version, 'local', str(duckdb_path), data_as_of, 'published', now, '{}'),
        )
        con.execute(
            'INSERT INTO active_snapshot (storage, version) VALUES (?, ?) ON CONFLICT(storage) DO UPDATE SET version=excluded.version',
            ('local', version),
        )
        from datetime import date as _date, timedelta as _timedelta
        start_d = _date(2026, 1, 1)
        end_d = _date.fromisoformat(data_as_of)
        dts = [(start_d + _timedelta(days=i)).isoformat() for i in range((end_d - start_d).days + 1)] if end_d >= start_d else [data_as_of]
        con.executemany(
            'INSERT INTO publish_registry VALUES (?, ?, ?, ?, ?, ?)',
            [(t, d, version, 'published', now, version) for t in ('dwd_users', 'dwd_activity') for d in dts],
        )
        con.commit()
    return wh


def _normalize_rows(rows: list[dict]) -> list[dict]:
    return sorted(
        [dict(r) for r in rows],
        key=lambda r: (r.get('dimension') is None, '' if r.get('dimension') is None else str(r.get('dimension'))),
    )


def _canonical_table_and_partition_hashes(
    users_rows: list[tuple],
    activity_rows: list[tuple],
) -> dict[str, object]:
    """Compute deterministic canonical SHA-256 hashes per table and per date partition."""
    def _hash_records(records: list[tuple], key_idx: int) -> str:
        encoded = '\n'.join(
            json.dumps([None if v is None else str(v) for v in rec], ensure_ascii=False, separators=(',', ':'))
            for rec in sorted(records, key=lambda r: tuple('' if x is None else str(x) for x in r))
        ).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()

    def _partition_hashes(records: list[tuple], part_idx: int) -> dict[str, str]:
        by_part: dict[str, list[tuple]] = {}
        for rec in records:
            by_part.setdefault(str(rec[part_idx]), []).append(rec)
        return {part: _hash_records(items, 0) for part, items in sorted(by_part.items())}

    return {
        'dwd_users': {
            'count': len(users_rows),
            'sha256': _hash_records(users_rows, 0),
            'partitions': _partition_hashes(users_rows, 1),
        },
        'dwd_activity': {
            'count': len(activity_rows),
            'sha256': _hash_records(activity_rows, 0),
            'partitions': _partition_hashes(activity_rows, 2),
        },
    }


def _assert_workflow_parity(pg_res: dict, duck_res: dict, *, dimension: str | None) -> None:
    assert pg_res['status'] == duck_res['status'], (pg_res, duck_res)
    assert pg_res['metric'] == duck_res['metric'] == 'dau'
    pg_rows = _normalize_rows(pg_res['rows'])
    duck_rows = _normalize_rows(duck_res['rows'])
    assert len(pg_rows) == len(duck_rows), (pg_rows, duck_rows)
    for pr, dr in zip(pg_rows, duck_rows):
        assert set(pr.keys()) == set(dr.keys())
        assert pr.get('dimension') == dr.get('dimension')
        if dimension == 'dt' and pr.get('dimension') is not None:
            assert isinstance(pr['dimension'], str)
            assert _ISO_DATE_RE.fullmatch(pr['dimension'])
        assert type(pr['value']) is int, f'Expected native int, got {type(pr["value"])!r}: {pr}'
        assert pr['value'] == dr['value']


@pytest.fixture(scope='session')
def evidence_report():
    report: dict[str, object] = {
        'suite': 'tests/test_stage1_dau_pg_pilot.py',
        'source_snapshot_version': FROZEN_SNAPSHOT_VERSION,
        'pg_target': {'host': PG_HOST, 'port': PG_PORT, 'database': PG_DB},
        'reconciliation': {},
        'tests': {},
    }
    try:
        yield report
    finally:
        evidence_dir = os.getenv('STAGE1_DAU_EVIDENCE_DIR', '').strip()
        if evidence_dir:
            report['generated_at_utc'] = datetime.now(timezone.utc).isoformat()
            out_dir = Path(evidence_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / 'stage1_acceptance_report.json').write_text(
                json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True),
                encoding='utf-8',
            )


@pytest.fixture(scope='module')
def frozen_snapshot() -> FrozenDwdSnapshot:
    assert FROZEN_DUCKDB_PATH.exists(), f'Missing frozen DuckDB snapshot: {FROZEN_DUCKDB_PATH}'
    return load_frozen_dwd_snapshot(
        FROZEN_DUCKDB_PATH,
        source_snapshot_version=FROZEN_SNAPSHOT_VERSION,
    )


def test_schema_date_columns_and_timezone(frozen_snapshot: FrozenDwdSnapshot, evidence_report: dict):
    """Verify physical DATE columns, UTC session timezones, ISO date strings, and native int counts."""
    config = _make_pg_config()
    publisher = PgDauPublisher(config)
    batch_id = f'stage1-schema-{uuid.uuid4().hex[:8]}'
    _publish_snapshot(publisher, frozen_snapshot, batch_id)

    with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
        tz_pub = pub_conn.query('SHOW TIME ZONE')
        pub_tz_val = next(iter(tz_pub[0].values()))
        assert pub_tz_val == 'UTC'

        col_rows = pub_conn.query(
            "SELECT table_name, column_name, data_type "
            "FROM information_schema.columns "
            "WHERE table_schema = 'dau_biz' "
            "  AND ((table_name = 'dwd_users' AND column_name = 'install_date') "
            "    OR (table_name = 'dwd_activity' AND column_name = 'dt') "
            "    OR (table_name = 'pg_batch_manifest' AND column_name = 'data_as_of')) "
            "ORDER BY table_name, column_name"
        )
        col_types = {(r['table_name'], r['column_name']): r['data_type'] for r in col_rows}
        assert col_types == {
            ('dwd_activity', 'dt'): 'date',
            ('dwd_users', 'install_date'): 'date',
            ('pg_batch_manifest', 'data_as_of'): 'date',
        }

    with _pg_conn(PG_READ_USER, PG_READ_PASSWORD) as read_conn:
        tz_read = read_conn.query('SHOW TIME ZONE')
        read_tz_val = next(iter(tz_read[0].values()))
        assert read_tz_val == 'UTC'

        ptr_rows = read_conn.query(
            "SELECT active_batch_id, data_as_of FROM dau_biz.v_active_dau_pointer WHERE pointer_name = 'dau_business_pg'"
        )
        assert len(ptr_rows) == 1
        assert ptr_rows[0]['active_batch_id'] == batch_id
        assert isinstance(ptr_rows[0]['data_as_of'], str)
        assert _ISO_DATE_RE.fullmatch(ptr_rows[0]['data_as_of'])

        sample_rows = read_conn.query(
            f"SELECT a.dt AS dimension, COUNT(DISTINCT a.user_id) AS value "
            f"FROM dau_biz.v_published_dwd_activity a "
            f"WHERE a.batch_id = {sql_literal(batch_id)} "
            f"GROUP BY a.dt ORDER BY a.dt"
        )
        assert len(sample_rows) >= 1
        for row in sample_rows:
            assert isinstance(row['dimension'], str)
            assert _ISO_DATE_RE.fullmatch(row['dimension'])
            assert type(row['value']) is int

    wh = PgDauWarehouse(config)
    wf = run_dau_workflow(
        Principal('stage1-content', 'content'),
        wh,
        start='2026-01-01',
        end='2026-01-14',
        dimension='dt',
    )
    assert wf['status'] == 'ok'
    assert len(wf['rows']) >= 1
    for row in wf['rows']:
        assert isinstance(row['dimension'], str)
        assert _ISO_DATE_RE.fullmatch(row['dimension'])
        assert type(row['value']) is int

    evidence_report['tests']['test_schema_date_columns_and_timezone'] = {
        'batch_id': batch_id,
        'column_types': {f'{t}.{c}': dt for (t, c), dt in col_types.items()},
        'publisher_timezone': pub_tz_val,
        'reader_timezone': read_tz_val,
        'sample_dt_rows': wf['rows'][:3],
    }


def test_three_account_least_privilege_isolation(frozen_snapshot: FrozenDwdSnapshot, evidence_report: dict):
    """Verify pg_dau_reader, pg_dau_publisher, and pg_app_state least-privilege boundaries."""
    config = _make_pg_config()
    publisher = PgDauPublisher(config)

    active_batch = f'stage1-rbac-active-{uuid.uuid4().hex[:8]}'
    _publish_snapshot(publisher, frozen_snapshot, active_batch)

    failed_batch = f'stage1-rbac-failed-{uuid.uuid4().hex[:8]}'
    staged_failed_id, failed_report = publisher.stage_and_validate(
        frozen_snapshot,
        batch_id=failed_batch,
        corrupt_activity_fn=lambda rows: [
            {**rows[0], 'user_id': 'corrupted_user_rbac_probe'},
            *rows[1:],
        ],
    )
    assert staged_failed_id == failed_batch
    assert failed_report['passed'] is False
    with pytest.raises(ValidationReconciliationError):
        publisher.promote_cas(failed_batch, expected_old_batch_id=active_batch)

    staging_batch = f'stage1-rbac-staging-{uuid.uuid4().hex[:8]}'
    app_probe_table = f'stage1_app_probe_{uuid.uuid4().hex[:8]}'

    try:
        with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
            pub_conn.execute('BEGIN')
            pub_conn.execute(
                "INSERT INTO dau_biz.pg_batch_manifest "
                "(batch_id, source_snapshot_version, content_hash, schema_version, data_as_of, status) "
                f"VALUES ({sql_literal(staging_batch)}, 'probe', 'probe_hash', 'v1', '2026-01-14', 'staging')"
            )
            pub_conn.execute(
                "INSERT INTO dau_biz.dwd_users (batch_id, user_id, install_date, install_channel_id, install_campaign_id, region) "
                f"VALUES ({sql_literal(staging_batch)}, 'u_staging_probe', '2026-01-01', 'ch1', 'cmp1', 'CN')"
            )
            pub_conn.execute(
                "INSERT INTO dau_biz.dwd_activity (batch_id, event_id, user_id, dt, drama_id, event_type, ingest_time) "
                f"VALUES ({sql_literal(staging_batch)}, 'ev_staging_probe', 'u_staging_probe', '2026-01-01', 'd1', 'play', '2026-01-01T00:00:00Z')"
            )
            pub_conn.execute('COMMIT')

        with _pg_conn(PG_APP_USER, PG_APP_PASSWORD) as app_conn:
            app_conn.execute(
                f'CREATE TABLE app_state_reserved.{app_probe_table} (id INT PRIMARY KEY, note TEXT)'
            )
            app_conn.execute(
                f"INSERT INTO app_state_reserved.{app_probe_table} (id, note) VALUES (1, 'isolated')"
            )
            app_rows = app_conn.query(f'SELECT id, note FROM app_state_reserved.{app_probe_table}')
            assert app_rows == [{'id': 1, 'note': 'isolated'}]

            for forbidden_sql in (
                'SELECT * FROM dau_biz.v_active_dau_pointer',
                'SELECT * FROM dau_biz.v_published_dwd_users LIMIT 1',
                'SELECT * FROM dau_biz.v_published_dwd_activity LIMIT 1',
                'SELECT * FROM dau_biz.dwd_activity LIMIT 1',
                'SELECT * FROM dau_biz.pg_batch_manifest LIMIT 1',
                "SELECT * FROM dau_biz.acquire_dau_lease(30, 'app_probe')",
                'CREATE TABLE dau_biz.app_forbidden_tbl (id INT)',
            ):
                with pytest.raises(PgError) as exc_info:
                    app_conn.execute(forbidden_sql)
                assert exc_info.value.code == '42501', (forbidden_sql, exc_info.value)

        with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
            for forbidden_sql in (
                f'SELECT * FROM app_state_reserved.{app_probe_table}',
                'CREATE TABLE app_state_reserved.pub_forbidden_tbl (id INT)',
            ):
                with pytest.raises(PgError) as exc_info:
                    pub_conn.execute(forbidden_sql)
                assert exc_info.value.code == '42501', (forbidden_sql, exc_info.value)

        with _pg_conn(PG_READ_USER, PG_READ_PASSWORD) as read_conn:
            ptr = read_conn.query(
                "SELECT active_batch_id, data_as_of FROM dau_biz.v_active_dau_pointer WHERE pointer_name = 'dau_business_pg'"
            )
            assert len(ptr) == 1 and ptr[0]['active_batch_id'] == active_batch

            u_cnt = read_conn.query(
                f'SELECT COUNT(*) AS cnt FROM dau_biz.v_published_dwd_users WHERE batch_id = {sql_literal(active_batch)}'
            )
            a_cnt = read_conn.query(
                f'SELECT COUNT(*) AS cnt FROM dau_biz.v_published_dwd_activity WHERE batch_id = {sql_literal(active_batch)}'
            )
            assert u_cnt[0]['cnt'] > 0 and a_cnt[0]['cnt'] > 0

            for hidden_batch in (staging_batch, failed_batch):
                for view_name in ('dau_biz.v_published_dwd_users', 'dau_biz.v_published_dwd_activity'):
                    hidden_rows = read_conn.query(
                        f'SELECT COUNT(*) AS cnt FROM {view_name} WHERE batch_id = {sql_literal(hidden_batch)}'
                    )
                    assert hidden_rows[0]['cnt'] == 0, (hidden_batch, view_name, hidden_rows)

            lease_rows = read_conn.query("SELECT lease_id, batch_id FROM dau_biz.acquire_dau_lease(30, 'dau_publisher')")
            assert len(lease_rows) == 1 and lease_rows[0]['batch_id'] == active_batch
            with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
                owner_rows = pub_conn.query(
                    f"SELECT owner FROM dau_biz.pg_inflight_leases WHERE lease_id = {sql_literal(lease_rows[0]['lease_id'])}"
                )
                assert owner_rows == [{'owner': PG_READ_USER}], owner_rows
                pub_lease = pub_conn.query("SELECT lease_id FROM dau_biz.acquire_dau_lease(30, 'pub_job')")
                pub_lease_id = pub_lease[0]['lease_id']
            try:
                cross_rel = read_conn.query(
                    f"SELECT dau_biz.release_dau_lease({sql_literal(pub_lease_id)}) AS released"
                )
                assert cross_rel[0]['released'] is False
            finally:
                with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
                    pub_conn.query(f"SELECT dau_biz.release_dau_lease({sql_literal(pub_lease_id)})")

            with pytest.raises(PgError) as ttl_exc:
                read_conn.query("SELECT * FROM dau_biz.acquire_dau_lease(3601, 'bad_ttl')")
            assert ttl_exc.value.code == 'P0001'

            rel_rows = read_conn.query(
                f"SELECT dau_biz.release_dau_lease({sql_literal(lease_rows[0]['lease_id'])}) AS released"
            )
            assert rel_rows[0]['released'] is True

            for forbidden_sql in (
                'SELECT * FROM dau_biz.dwd_activity LIMIT 1',
                'SELECT * FROM dau_biz.dwd_users LIMIT 1',
                'SELECT * FROM dau_biz.pg_batch_manifest LIMIT 1',
                'SELECT * FROM dau_biz.pg_active_pointer LIMIT 1',
                'SELECT * FROM dau_biz.pg_publish_events LIMIT 1',
                'SELECT * FROM dau_biz.pg_inflight_leases LIMIT 1',
                "INSERT INTO dau_biz.dwd_users (batch_id, user_id, install_date) VALUES ('x', 'u', '2026-01-01')",
                "UPDATE dau_biz.dwd_users SET region = 'XX' WHERE batch_id = 'none'",
                "DELETE FROM dau_biz.dwd_activity WHERE batch_id = 'none'",
                "DELETE FROM dau_biz.v_published_dwd_activity WHERE batch_id = 'none'",
                'CREATE TABLE dau_biz.reader_forbidden_tbl (id INT)',
                f'SELECT * FROM app_state_reserved.{app_probe_table}',
                'CREATE TABLE app_state_reserved.reader_forbidden_tbl (id INT)',
            ):
                with pytest.raises(PgError) as exc_info:
                    read_conn.execute(forbidden_sql)
                assert exc_info.value.code == '42501', (forbidden_sql, exc_info.value)

    finally:
        with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
            pub_conn.execute(f'DELETE FROM dau_biz.dwd_activity WHERE batch_id = {sql_literal(staging_batch)}')
            pub_conn.execute(f'DELETE FROM dau_biz.dwd_users WHERE batch_id = {sql_literal(staging_batch)}')
            pub_conn.execute(f'DELETE FROM dau_biz.pg_batch_manifest WHERE batch_id = {sql_literal(staging_batch)}')
        with _pg_conn(PG_APP_USER, PG_APP_PASSWORD) as app_conn:
            app_conn.execute(f'DROP TABLE IF EXISTS app_state_reserved.{app_probe_table}')

    evidence_report['tests']['test_three_account_least_privilege_isolation'] = {
        'active_batch': active_batch,
        'hidden_batches_verified': [staging_batch, failed_batch],
        'reader_42501_verified': True,
        'app_state_42501_verified': True,
        'publisher_42501_verified': True,
    }


def test_fixed_snapshot_duckdb_reconciliation_and_metric_equivalence(
    tmp_path: Path,
    frozen_snapshot: FrozenDwdSnapshot,
    monkeypatch,
    evidence_report: dict,
):
    """Verify full two-way DuckDB reconciliation, run_dau_workflow parity, and /ask RBAC + routing."""
    duck_sha_before = _file_sha256(FROZEN_DUCKDB_PATH)
    reg_sha_before = _file_sha256(REGISTRY_SQLITE_PATH) if REGISTRY_SQLITE_PATH.exists() else None

    config = _make_pg_config()
    publisher = PgDauPublisher(config)
    batch_id = f'stage1-fixed-{uuid.uuid4().hex[:8]}'
    _publish_snapshot(publisher, frozen_snapshot, batch_id)

    with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
        rec_report = reconcile_pg_batch_with_duckdb(pub_conn, batch_id, frozen_snapshot)
        assert rec_report['passed'] is True, rec_report
        for tbl_name in ('dwd_users', 'dwd_activity'):
            tbl_rep = rec_report[tbl_name]
            assert tbl_rep['passed'] is True, (tbl_name, tbl_rep)
            assert tbl_rep['expected_rows'] == tbl_rep['actual_rows']
            assert tbl_rep['missing_in_pg'] == []
            assert tbl_rep['extra_in_pg'] == []
            assert tbl_rep['expected_sha256'] == tbl_rep['actual_sha256']
            assert tbl_rep['partition_mismatches'] == {}

        pg_users = pub_conn.query(
            f'SELECT user_id, install_date, install_channel_id, install_campaign_id, region '
            f'FROM dau_biz.dwd_users WHERE batch_id = {sql_literal(batch_id)} ORDER BY user_id'
        )
        pg_activity = pub_conn.query(
            f'SELECT event_id, user_id, dt, drama_id, event_type, ingest_time '
            f'FROM dau_biz.dwd_activity WHERE batch_id = {sql_literal(batch_id)} ORDER BY event_id'
        )

    duck_con = duckdb.connect(str(FROZEN_DUCKDB_PATH), read_only=True)
    try:
        duck_users_rows = duck_con.execute(
            'SELECT user_id, install_date, install_channel_id, install_campaign_id, region FROM dwd_users ORDER BY user_id'
        ).fetchall()
        duck_act_rows = duck_con.execute(
            'SELECT event_id, user_id, dt, drama_id, event_type, ingest_time FROM dwd_activity ORDER BY event_id'
        ).fetchall()
    finally:
        duck_con.close()

    pg_users_tuples = [
        (r['user_id'], r['install_date'], r['install_channel_id'], r['install_campaign_id'], r['region'])
        for r in pg_users
    ]
    pg_act_tuples = [
        (r['event_id'], r['user_id'], r['dt'], r['drama_id'], r['event_type'], r['ingest_time'])
        for r in pg_activity
    ]

    duck_user_pks = {r[0] for r in duck_users_rows}
    pg_user_pks = {r[0] for r in pg_users_tuples}
    assert sorted(duck_user_pks - pg_user_pks) == []
    assert sorted(pg_user_pks - duck_user_pks) == []

    duck_act_pks = {r[0] for r in duck_act_rows}
    pg_act_pks = {r[0] for r in pg_act_tuples}
    assert sorted(duck_act_pks - pg_act_pks) == []
    assert sorted(pg_act_pks - duck_act_pks) == []

    duck_hashes = _canonical_table_and_partition_hashes(duck_users_rows, duck_act_rows)
    pg_hashes = _canonical_table_and_partition_hashes(pg_users_tuples, pg_act_tuples)
    assert duck_hashes == pg_hashes

    duck_wh = _make_readonly_duckdb_warehouse(
        tmp_path,
        FROZEN_DUCKDB_PATH,
        version=FROZEN_SNAPSHOT_VERSION,
        data_as_of='2026-01-14',
    )
    pg_wh = PgDauWarehouse(config)
    content_principal = Principal('stage1-content-user', 'content')

    query_calls = {'pg_wh_query': 0, 'executed_sqls': []}
    orig_pg_wh_query = PgDauWarehouse.query
    orig_wire_execute = PgWireConnection.execute

    def spy_pg_wh_query(self, *args, **kwargs):
        query_calls['pg_wh_query'] += 1
        return orig_pg_wh_query(self, *args, **kwargs)

    def spy_wire_execute(self, sql, *args, **kwargs):
        query_calls['executed_sqls'].append(str(sql))
        return orig_wire_execute(self, sql, *args, **kwargs)

    monkeypatch.setattr(PgDauWarehouse, 'query', spy_pg_wh_query)
    monkeypatch.setattr(PgWireConnection, 'execute', spy_wire_execute)

    dim_comparisons = {}
    for dim in (None, 'dt', 'install_channel', 'install_campaign'):
        pg_res = run_dau_workflow(content_principal, pg_wh, start='2026-01-01', end='2026-01-14', dimension=dim)
        duck_res = run_dau_workflow(content_principal, duck_wh, start='2026-01-01', end='2026-01-14', dimension=dim)
        _assert_workflow_parity(pg_res, duck_res, dimension=dim)
        dim_comparisons[str(dim)] = _normalize_rows(pg_res['rows'])

    for start_d, end_d in (('2026-01-07', '2026-01-07'), ('2026-01-10', '2026-01-14')):
        pg_b = run_dau_workflow(content_principal, pg_wh, start=start_d, end=end_d, dimension=None)
        duck_b = run_dau_workflow(content_principal, duck_wh, start=start_d, end=end_d, dimension=None)
        _assert_workflow_parity(pg_b, duck_b, dimension=None)

    authorized_roles_verified = ['content']
    for role in ('finance', 'admin'):
        role_principal = Principal(f'stage1-{role}-user', role)
        for dim in (None, 'dt', 'install_channel', 'install_campaign'):
            pg_role_res = run_dau_workflow(
                role_principal, pg_wh, start='2026-01-01', end='2026-01-14', dimension=dim
            )
            duck_role_res = run_dau_workflow(
                role_principal, duck_wh, start='2026-01-01', end='2026-01-14', dimension=dim
            )
            _assert_workflow_parity(pg_role_res, duck_role_res, dimension=dim)
        authorized_roles_verified.append(role)

    query_calls['pg_wh_query'] = 0
    query_calls['executed_sqls'].clear()
    future_res = run_dau_workflow(content_principal, pg_wh, start='2026-01-14', end='2026-01-15', dimension=None)
    assert future_res['status'] == 'invalid_params'
    assert future_res['error_category'] == 'invalid_date_window'
    assert query_calls['pg_wh_query'] == 0
    _assert_only_metadata_status_sqls(query_calls['executed_sqls'])

    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setenv('LLM_ALLOW_LIVE', '0')
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')
    monkeypatch.setenv('AGENT_ROUTING_ENABLED', '1')

    def fail_rag(*args, **kwargs):
        raise AssertionError('Knowledge retriever should not be invoked for pure workflow or refused requests')

    app_root = tmp_path / 'api_state'
    app = api_mod.create_app(
        root=app_root,
        warehouse=pg_wh,
        routing_enabled=True,
        knowledge_retriever=fail_rag,
        workflow_registry=default_registry(),
    )
    assert app.state.warehouse is pg_wh

    hitl_calls = {'count': 0}
    orig_hitl = app.state.hitl_store.create_or_get

    def spy_hitl(*args, **kwargs):
        hitl_calls['count'] += 1
        return orig_hitl(*args, **kwargs)

    monkeypatch.setattr(app.state.hitl_store, 'create_or_get', spy_hitl)

    with TestClient(app) as client:
        resp_ok = client.post(
            '/ask',
            headers={'Authorization': 'Bearer demo-content'},
            json={'question': '查询 2026-01-01 到 2026-01-14 按天 日活'},
        )
        assert resp_ok.status_code == 200
        body_ok = resp_ok.json()
        assert body_ok['behavior'] == 'answer', body_ok
        assert body_ok['route'] == 'workflow'
        assert body_ok['workflow_status'] == 'ok'
        assert body_ok['published_batch'] == batch_id
        assert body_ok['snapshot']['batch_id'] == batch_id
        assert _normalize_rows(body_ok['rows']) == dim_comparisons['dt']
        for row in body_ok['rows']:
            assert isinstance(row['dimension'], str)
            assert _ISO_DATE_RE.fullmatch(row['dimension'])
            assert type(row['value']) is int

        query_calls['pg_wh_query'] = 0
        query_calls['executed_sqls'].clear()
        hitl_calls['count'] = 0
        resp_ads = client.post(
            '/ask',
            headers={'Authorization': 'Bearer demo-ads'},
            json={'question': '查询 2026-01-01 到 2026-01-14 日活'},
        )
        assert resp_ads.status_code == 200
        body_ads = resp_ads.json()
        assert body_ads['behavior'] == 'refuse'
        assert body_ads['route'] == 'refuse'
        assert body_ads['error_category'] == 'metric_not_authorized'
        assert query_calls['pg_wh_query'] == 0
        _assert_only_metadata_status_sqls(query_calls['executed_sqls'])
        assert hitl_calls['count'] == 0

        query_calls['pg_wh_query'] = 0
        query_calls['executed_sqls'].clear()
        hitl_calls['count'] = 0
        resp_mixed = client.post(
            '/ask',
            headers={'Authorization': 'Bearer demo-content'},
            json={'question': '查询 2026-01-01 到 2026-01-14 的日活以及广告花费'},
        )
        assert resp_mixed.status_code == 200
        body_mixed = resp_mixed.json()
        assert body_mixed['behavior'] == 'refuse'
        assert body_mixed['route'] == 'refuse'
        assert body_mixed['error_category'] == 'metric_not_authorized'
        assert query_calls['pg_wh_query'] == 0
        _assert_only_metadata_status_sqls(query_calls['executed_sqls'])
        assert hitl_calls['count'] == 0

    assert _file_sha256(FROZEN_DUCKDB_PATH) == duck_sha_before
    if reg_sha_before is not None:
        assert _file_sha256(REGISTRY_SQLITE_PATH) == reg_sha_before

    evidence_report['reconciliation'] = {
        'batch_id': batch_id,
        'source_snapshot_version': FROZEN_SNAPSHOT_VERSION,
        'reconcile_report': rec_report if isinstance(rec_report, dict) else {'passed': True},
        'missing_in_pg': {'dwd_users': [], 'dwd_activity': []},
        'extra_in_pg': {'dwd_users': [], 'dwd_activity': []},
        'hashes': pg_hashes,
    }
    evidence_report['tests']['test_fixed_snapshot_duckdb_reconciliation_and_metric_equivalence'] = {
        'batch_id': batch_id,
        'authorized_roles_verified': authorized_roles_verified,
        'dimension_row_counts': {k: len(v) for k, v in dim_comparisons.items()},
        'ask_content_rows': len(body_ok['rows']),
        'ask_ads_refused_zero_pg': True,
        'ask_mixed_refused_zero_pg': True,
    }


def test_93_day_boundary_non_additive_null_dim_and_empty_equivalence(
    tmp_path: Path,
    monkeypatch,
    evidence_report: dict,
):
    """Verify 93-day max window, 94-day rejection, non-additive dedup, NULL dims, and empty windows."""
    start_day = date(2026, 1, 1)
    # 95-day span: 2026-01-01 .. 2026-04-05; empty activity gap: 2026-02-15 .. 2026-02-17
    gap_days = {'2026-02-15', '2026-02-16', '2026-02-17'}

    users = [
        {
            'user_id': 'u_repeat_1',
            'install_date': '2026-01-01',
            'install_channel_id': 'ch_alpha',
            'install_campaign_id': 'cmp_alpha_1',
            'region': 'CN',
        },
        {
            'user_id': 'u_repeat_2',
            'install_date': '2026-01-02',
            'install_channel_id': 'ch_beta',
            'install_campaign_id': 'cmp_beta_1',
            'region': 'US',
        },
        {
            'user_id': 'u_null_dim',
            'install_date': '2026-01-02',
            'install_channel_id': None,
            'install_campaign_id': None,
            'region': 'CN',
        },
    ]

    activity = []
    ev_seq = 0
    for offset in range(95):
        day_str = (start_day + timedelta(days=offset)).isoformat()
        if day_str in gap_days:
            continue
        # Repeat user active on every non-gap day + extra intra-day event every 3 days.
        ev_seq += 1
        activity.append(
            {
                'event_id': f'ev_{ev_seq:05d}',
                'user_id': 'u_repeat_1',
                'dt': day_str,
                'drama_id': 'drama_01',
                'event_type': 'play',
                'ingest_time': f'{day_str}T01:00:00Z',
            }
        )
        if offset % 3 == 0:
            ev_seq += 1
            activity.append(
                {
                    'event_id': f'ev_{ev_seq:05d}',
                    'user_id': 'u_repeat_1',
                    'dt': day_str,
                    'drama_id': 'drama_02',
                    'event_type': 'complete',
                    'ingest_time': f'{day_str}T02:00:00Z',
                }
            )
        if offset % 2 == 0 and offset >= 1:
            ev_seq += 1
            activity.append(
                {
                    'event_id': f'ev_{ev_seq:05d}',
                    'user_id': 'u_repeat_2',
                    'dt': day_str,
                    'drama_id': 'drama_01',
                    'event_type': 'unlock',
                    'ingest_time': f'{day_str}T03:00:00Z',
                }
            )

    # NULL-dimension user active on multiple days inside the 93-day window.
    for day_str in ('2026-01-02', '2026-02-01', '2026-04-03'):
        ev_seq += 1
        activity.append(
            {
                'event_id': f'ev_{ev_seq:05d}',
                'user_id': 'u_null_dim',
                'dt': day_str,
                'drama_id': 'drama_03',
                'event_type': 'play',
                'ingest_time': f'{day_str}T04:00:00Z',
            }
        )

    # One unique user on day 94 (2026-04-04) and day 95 (2026-04-05)
    users.append(
        {
            'user_id': 'u_tail_95',
            'install_date': '2026-04-04',
            'install_channel_id': 'ch_alpha',
            'install_campaign_id': 'cmp_alpha_1',
            'region': 'CN',
        }
    )
    for day_str in ('2026-04-04', '2026-04-05'):
        ev_seq += 1
        activity.append(
            {
                'event_id': f'ev_{ev_seq:05d}',
                'user_id': 'u_tail_95',
                'dt': day_str,
                'drama_id': 'drama_01',
                'event_type': 'play',
                'ingest_time': f'{day_str}T05:00:00Z',
            }
        )

    synth_version = f'vsynth95_{uuid.uuid4().hex[:8]}'
    synth_duck_path = tmp_path / 'synth_95d.duckdb'
    con = duckdb.connect(str(synth_duck_path))
    try:
        con.execute(
            'CREATE TABLE dwd_users ('
            'user_id VARCHAR, install_date VARCHAR, install_channel_id VARCHAR, '
            'install_campaign_id VARCHAR, region VARCHAR)'
        )
        con.executemany(
            'INSERT INTO dwd_users VALUES (?, ?, ?, ?, ?)',
            [
                (u['user_id'], u['install_date'], u['install_channel_id'], u['install_campaign_id'], u['region'])
                for u in users
            ],
        )
        con.execute(
            'CREATE TABLE dwd_activity ('
            'event_id VARCHAR, user_id VARCHAR, dt VARCHAR, drama_id VARCHAR, '
            'event_type VARCHAR, ingest_time VARCHAR)'
        )
        con.executemany(
            'INSERT INTO dwd_activity VALUES (?, ?, ?, ?, ?, ?)',
            [
                (a['event_id'], a['user_id'], a['dt'], a['drama_id'], a['event_type'], a['ingest_time'])
                for a in activity
            ],
        )
        con.execute('CHECKPOINT')
    finally:
        con.close()

    duck_wh = _make_readonly_duckdb_warehouse(
        tmp_path,
        synth_duck_path,
        version=synth_version,
        data_as_of='2026-04-05',
    )
    snapshot = _build_snapshot(users, activity, synth_version, data_as_of='2026-04-05')

    config = _make_pg_config()
    publisher = PgDauPublisher(config)
    batch_id = f'stage1-95d-{uuid.uuid4().hex[:8]}'
    _publish_snapshot(publisher, snapshot, batch_id)

    pg_wh = PgDauWarehouse(config)
    principal = Principal('stage1-content-95d', 'content')

    # 1. Exact 93-day window (2026-01-01 .. 2026-04-03) succeeds and matches DuckDB strictly.
    pg_93_total = run_dau_workflow(principal, pg_wh, start='2026-01-01', end='2026-04-03', dimension=None)
    duck_93_total = run_dau_workflow(principal, duck_wh, start='2026-01-01', end='2026-04-03', dimension=None)
    _assert_workflow_parity(pg_93_total, duck_93_total, dimension=None)
    assert pg_93_total['status'] == 'ok'
    assert pg_93_total['rows'] == [{'value': 3}]

    pg_93_dt = run_dau_workflow(principal, pg_wh, start='2026-01-01', end='2026-04-03', dimension='dt')
    duck_93_dt = run_dau_workflow(principal, duck_wh, start='2026-01-01', end='2026-04-03', dimension='dt')
    _assert_workflow_parity(pg_93_dt, duck_93_dt, dimension='dt')

    sum_daily = sum(r['value'] for r in pg_93_dt['rows'])
    assert pg_93_total['rows'][0]['value'] < sum_daily

    # 2. NULL dimension grouping parity.
    for dim in ('install_channel', 'install_campaign'):
        pg_dim = run_dau_workflow(principal, pg_wh, start='2026-01-01', end='2026-04-03', dimension=dim)
        duck_dim = run_dau_workflow(principal, duck_wh, start='2026-01-01', end='2026-04-03', dimension=dim)
        _assert_workflow_parity(pg_dim, duck_dim, dimension=dim)
        assert any(r['dimension'] is None and r['value'] == 1 for r in pg_dim['rows'])

    # 3. 94-day window (2026-01-01 .. 2026-04-04) rejected with 0 PG data queries.
    pg_calls = {'wh': 0, 'executed_sqls': []}
    orig_wh_query = PgDauWarehouse.query
    orig_wire_execute = PgWireConnection.execute

    def spy_wh_query(self, *args, **kwargs):
        pg_calls['wh'] += 1
        return orig_wh_query(self, *args, **kwargs)

    def spy_wire_execute(self, sql, *args, **kwargs):
        pg_calls['executed_sqls'].append(str(sql))
        return orig_wire_execute(self, sql, *args, **kwargs)

    monkeypatch.setattr(PgDauWarehouse, 'query', spy_wh_query)
    monkeypatch.setattr(PgWireConnection, 'execute', spy_wire_execute)

    res_94 = run_dau_workflow(principal, pg_wh, start='2026-01-01', end='2026-04-04', dimension=None)
    assert res_94['status'] == 'invalid_params'
    assert res_94['error_category'] == 'invalid_date_window'
    assert pg_calls['wh'] == 0
    _assert_only_metadata_status_sqls(pg_calls['executed_sqls'])

    # 4. Empty window equivalence on gap dates 2026-02-15 .. 2026-02-17.
    pg_empty_total = run_dau_workflow(principal, pg_wh, start='2026-02-15', end='2026-02-17', dimension=None)
    duck_empty_total = run_dau_workflow(principal, duck_wh, start='2026-02-15', end='2026-02-17', dimension=None)
    assert pg_empty_total['status'] == 'ok' and duck_empty_total['status'] == 'ok'
    assert pg_empty_total['rows'] == [{'value': 0}]
    assert duck_empty_total['rows'] == [{'value': 0}]

    pg_empty_dt = run_dau_workflow(principal, pg_wh, start='2026-02-15', end='2026-02-17', dimension='dt')
    duck_empty_dt = run_dau_workflow(principal, duck_wh, start='2026-02-15', end='2026-02-17', dimension='dt')
    assert pg_empty_dt['status'] == 'empty' and duck_empty_dt['status'] == 'empty'
    assert pg_empty_dt['rows'] == [] and duck_empty_dt['rows'] == []

    evidence_report['tests']['test_93_day_boundary_non_additive_null_dim_and_empty_equivalence'] = {
        'batch_id': batch_id,
        '93d_dedup_dau': pg_93_total['rows'][0]['value'],
        '93d_sum_of_daily': sum_daily,
        '94d_rejected': res_94['error_category'],
        'empty_total': pg_empty_total['rows'],
        'empty_dt_status': pg_empty_dt['status'],
    }


def test_corrupt_staging_cas_concurrency_pinning_rollback_and_gc(evidence_report: dict):
    """Verify failed corrupt staging, CAS race, lease pinning across promotion, GC, and rollback."""
    config = _make_pg_config()
    publisher = PgDauPublisher(config)
    wh = PgDauWarehouse(config)

    # Distinct deterministic snapshots for Batch A (2 users), Batch B (3 users), Batch C (4 users).
    def make_batch_snapshot(tag: str, user_count: int) -> FrozenDwdSnapshot:
        u_rows = [
            {
                'user_id': f'u_{tag}_{i}',
                'install_date': '2026-01-01',
                'install_channel_id': 'ch_1',
                'install_campaign_id': 'cmp_1',
                'region': 'CN',
            }
            for i in range(user_count)
        ]
        a_rows = [
            {
                'event_id': f'ev_{tag}_{i}',
                'user_id': f'u_{tag}_{i}',
                'dt': '2026-01-01',
                'drama_id': 'd_1',
                'event_type': 'play',
                'ingest_time': '2026-01-01T00:00:00Z',
            }
            for i in range(user_count)
        ]
        return _build_snapshot(u_rows, a_rows, f'v_{tag}_{uuid.uuid4().hex[:6]}', data_as_of='2026-01-01')

    snap_a = make_batch_snapshot('a', 2)
    snap_b = make_batch_snapshot('b', 3)
    snap_b_alt = make_batch_snapshot('b_alt', 3)
    snap_c = make_batch_snapshot('c', 4)

    batch_a = f'stage1-life-a-{uuid.uuid4().hex[:8]}'
    batch_b1 = f'stage1-life-b1-{uuid.uuid4().hex[:8]}'
    batch_b2 = f'stage1-life-b2-{uuid.uuid4().hex[:8]}'
    batch_c = f'stage1-life-c-{uuid.uuid4().hex[:8]}'
    corrupt_batch = f'stage1-life-corrupt-{uuid.uuid4().hex[:8]}'

    _publish_snapshot(publisher, snap_a, batch_a)
    assert _active_batch_id() == batch_a

    # 1. Corrupt staging fails reconciliation -> manifest 'failed', active pointer unchanged, reader sees 0 rows.
    corrupt_bid, corrupt_report = publisher.stage_and_validate(
        snap_a,
        batch_id=corrupt_batch,
        corrupt_activity_fn=lambda rows: [
            {**rows[0], 'event_id': f"{rows[0]['event_id']}_corrupted_pk"},
            *rows[1:],
        ],
    )
    assert corrupt_bid == corrupt_batch
    assert corrupt_report['passed'] is False
    with pytest.raises(ValidationReconciliationError):
        publisher.promote_cas(corrupt_batch, expected_old_batch_id=batch_a)

    assert _active_batch_id() == batch_a
    with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
        m_rows = pub_conn.query(
            f'SELECT status FROM dau_biz.pg_batch_manifest WHERE batch_id = {sql_literal(corrupt_batch)}'
        )
        assert len(m_rows) == 1 and m_rows[0]['status'] == 'failed'
        fail_events = pub_conn.query(
            "SELECT event_type, to_batch_id FROM dau_biz.pg_publish_events "
            f"WHERE event_type = 'fail_validation' AND to_batch_id = {sql_literal(corrupt_batch)}"
        )
        assert len(fail_events) >= 1

    with _pg_conn(PG_READ_USER, PG_READ_PASSWORD) as read_conn:
        corrupt_visible = read_conn.query(
            f'SELECT COUNT(*) AS cnt FROM dau_biz.v_published_dwd_activity WHERE batch_id = {sql_literal(corrupt_batch)}'
        )
        assert corrupt_visible[0]['cnt'] == 0

    # 1b. Mid-load crash during stage_and_validate rolls back cleanly with 0 persisted rows.
    crash_batch = f'stage1-life-crash-{uuid.uuid4().hex[:8]}'

    def simulate_mid_load_crash(conn: PgWireConnection, bid: str) -> None:
        raise RuntimeError(f'simulated_mid_load_crash:{bid}')

    with pytest.raises(RuntimeError, match='simulated_mid_load_crash'):
        publisher.stage_and_validate(snap_a, batch_id=crash_batch, corrupt_activity_fn=simulate_mid_load_crash)

    assert _active_batch_id() == batch_a
    with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
        for tbl in ('dau_biz.dwd_activity', 'dau_biz.dwd_users', 'dau_biz.pg_batch_manifest'):
            cnt = pub_conn.query(f'SELECT COUNT(*) AS cnt FROM {tbl} WHERE batch_id = {sql_literal(crash_batch)}')
            assert cnt[0]['cnt'] == 0, (tbl, cnt)

    # 1c. GC with target_batch_id ignores 'validated' batch and purges expired leases.
    validated_batch = f'stage1-life-validated-{uuid.uuid4().hex[:8]}'
    _, val_rep = publisher.stage_and_validate(snap_a, batch_id=validated_batch)
    assert val_rep['passed'] is True
    expired_lease_id = f'expired_{uuid.uuid4().hex[:12]}'
    with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
        pub_conn.execute(
            'INSERT INTO dau_biz.pg_inflight_leases (lease_id, batch_id, acquired_at, expires_at, owner) '
            f"VALUES ({sql_literal(expired_lease_id)}, {sql_literal(batch_a)}, now() - interval '120 seconds', "
            "now() - interval '60 seconds', 'expired_test')"
        )
    gc_val_res = publisher.gc_retired_batches(target_batch_id=validated_batch)
    assert gc_val_res['deleted_batches'] == []
    with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
        exp_cnt = pub_conn.query(
            f'SELECT COUNT(*) AS cnt FROM dau_biz.pg_inflight_leases WHERE lease_id = {sql_literal(expired_lease_id)}'
        )
        val_st = pub_conn.query(
            f'SELECT status FROM dau_biz.pg_batch_manifest WHERE batch_id = {sql_literal(validated_batch)}'
        )
        assert exp_cnt[0]['cnt'] == 0
        assert val_st == [{'status': 'validated'}]

    # 2. Acquire pinned lease on Batch A BEFORE concurrent promotion of Batch B.
    lease_a = wh.acquire_pinned_lease()
    pinned_bid = _lease_batch_id(lease_a)
    if pinned_bid is not None:
        assert pinned_bid == batch_a

    lease_released = False
    try:
        # 3. Concurrent CAS race: two threads race promote_cas with expected_old_batch_id=batch_a.
        publisher.stage_and_validate(snap_b, batch_id=batch_b1)
        publisher.stage_and_validate(snap_b_alt, batch_id=batch_b2)

        barrier = threading.Barrier(2)
        outcomes: dict[str, str] = {}
        outcomes_lock = threading.Lock()

        def race_promote(candidate_batch: str):
            local_pub = PgDauPublisher(config)
            barrier.wait(timeout=10)
            try:
                local_pub.promote_cas(candidate_batch, expected_old_batch_id=batch_a)
                with outcomes_lock:
                    outcomes[candidate_batch] = 'promoted'
            except CasConflictError:
                with outcomes_lock:
                    outcomes[candidate_batch] = 'cas_conflict'

        t1 = threading.Thread(target=race_promote, args=(batch_b1,))
        t2 = threading.Thread(target=race_promote, args=(batch_b2,))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        assert not t1.is_alive() and not t2.is_alive()
        assert sorted(outcomes.values()) == ['cas_conflict', 'promoted'], outcomes

        batch_b = next(k for k, v in outcomes.items() if v == 'promoted')
        assert _active_batch_id() == batch_b

        # Query with pinned_lease still reads Batch A (value=2), while unpinned reads Batch B (value=3).
        dau_sql = "SELECT COUNT(DISTINCT user_id) AS value FROM dwd_activity WHERE dt BETWEEN '2026-01-01' AND '2026-01-01'"
        pinned_rows = wh.query(dau_sql, pinned_lease=lease_a)
        active_rows = wh.query(dau_sql)
        assert pinned_rows == [{'value': 2}]
        assert active_rows == [{'value': 3}]

        # 4. Promote Batch C so Batch A is neither active (batch_c) nor previous (batch_b).
        _publish_snapshot(publisher, snap_c, batch_c)
        assert _active_batch_id() == batch_c
        assert wh.query(dau_sql) == [{'value': 4}]

        # GC while lease_a is active MUST skip Batch A (leased), Batch B (previous), and Batch C (active).
        publisher.gc_retired_batches()
        assert wh.query(dau_sql, pinned_lease=lease_a) == [{'value': 2}]
        with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
            for kept_batch in (batch_a, batch_b, batch_c):
                row_cnt = pub_conn.query(
                    f'SELECT COUNT(*) AS cnt FROM dau_biz.dwd_activity WHERE batch_id = {sql_literal(kept_batch)}'
                )
                assert row_cnt[0]['cnt'] > 0, f'{kept_batch} should not have been GCed yet'
                st = pub_conn.query(
                    f'SELECT status FROM dau_biz.pg_batch_manifest WHERE batch_id = {sql_literal(kept_batch)}'
                )
                assert st[0]['status'] != 'retired'

        # Release lease on Batch A -> retention_seconds=3600 skips newly eligible batch;
        # retention_seconds=0 deletes Batch A rows and marks manifest 'retired'.
        assert wh.release_pinned_lease(_lease_id(lease_a)) is True
        lease_released = True

        gc_retained = publisher.gc_retired_batches(retention_seconds=3600, target_batch_id=batch_a)
        assert gc_retained['deleted_batches'] == []
        with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
            a_act_kept = pub_conn.query(
                f'SELECT COUNT(*) AS cnt FROM dau_biz.dwd_activity WHERE batch_id = {sql_literal(batch_a)}'
            )
            a_usr_kept = pub_conn.query(
                f'SELECT COUNT(*) AS cnt FROM dau_biz.dwd_users WHERE batch_id = {sql_literal(batch_a)}'
            )
            a_man_kept = pub_conn.query(
                f'SELECT status FROM dau_biz.pg_batch_manifest WHERE batch_id = {sql_literal(batch_a)}'
            )
            assert a_act_kept[0]['cnt'] > 0
            assert a_usr_kept[0]['cnt'] > 0
            assert a_man_kept[0]['status'] != 'retired'

        gc_expired = publisher.gc_retired_batches(retention_seconds=0, target_batch_id=batch_a)
        assert gc_expired['deleted_batches'] == [batch_a]

        with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
            a_act = pub_conn.query(
                f'SELECT COUNT(*) AS cnt FROM dau_biz.dwd_activity WHERE batch_id = {sql_literal(batch_a)}'
            )
            a_usr = pub_conn.query(
                f'SELECT COUNT(*) AS cnt FROM dau_biz.dwd_users WHERE batch_id = {sql_literal(batch_a)}'
            )
            a_man = pub_conn.query(
                f'SELECT status FROM dau_biz.pg_batch_manifest WHERE batch_id = {sql_literal(batch_a)}'
            )
            assert a_act[0]['cnt'] == 0
            assert a_usr[0]['cnt'] == 0
            assert a_man[0]['status'] == 'retired'

        # 5. Rollback CAS from Batch C to previous Batch B -> pointer, audit row, and reader reflect Batch B.
        _rollback_cas(publisher, batch_c)
        assert _active_batch_id() == batch_b
        assert wh.status()['batch_id'] == batch_b
        assert wh.query(dau_sql) == [{'value': 3}]

        with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as pub_conn:
            rb_events = pub_conn.query(
                "SELECT event_type, from_batch_id, to_batch_id "
                "FROM dau_biz.pg_publish_events "
                f"WHERE event_type = 'rollback' AND from_batch_id = {sql_literal(batch_c)} "
                f"AND to_batch_id = {sql_literal(batch_b)}"
            )
            assert len(rb_events) >= 1
    finally:
        if not lease_released:
            try:
                wh.release_pinned_lease(_lease_id(lease_a))
            except Exception:
                pass

    evidence_report['tests']['test_corrupt_staging_cas_concurrency_pinning_rollback_and_gc'] = {
        'corrupt_batch': corrupt_batch,
        'batch_a': batch_a,
        'cas_outcomes': outcomes,
        'batch_c': batch_c,
        'rolled_back_to': batch_b,
    }


def test_statement_lock_timeout_and_active_backend_cancel(
    frozen_snapshot: FrozenDwdSnapshot,
    evidence_report: dict,
):
    """Verify statement_timeout, lock_timeout, and active PG backend CancelRequest (57014)."""
    config = _make_pg_config()
    publisher = PgDauPublisher(config)
    batch_id = f'stage1-cancel-{uuid.uuid4().hex[:8]}'
    _publish_snapshot(publisher, frozen_snapshot, batch_id)
    wh = PgDauWarehouse(config)

    # 1. statement_timeout
    with pytest.raises(TimeoutError):
        wh.query('SELECT pg_sleep(5)', timeout=0.3)

    # 2. lock_timeout under ACCESS EXCLUSIVE lock held by publisher
    with _pg_conn(PG_PUB_USER, PG_PUB_PASSWORD) as lock_conn:
        lock_conn.execute('BEGIN')
        try:
            lock_conn.execute('LOCK TABLE dau_biz.dwd_activity IN ACCESS EXCLUSIVE MODE')
            with pytest.raises(TimeoutError):
                wh.query(
                    'SELECT COUNT(DISTINCT user_id) AS value FROM dwd_activity',
                    timeout=5.0,
                    lock_timeout_ms=200,
                )
        finally:
            lock_conn.execute('ROLLBACK')

    # 3. Active backend cancellation via CancelRequest
    reader_conn = PgWireConnection.connect(
        host=PG_HOST,
        port=PG_PORT,
        database=PG_DB,
        user=PG_READ_USER,
        password=PG_READ_PASSWORD,
        timezone='UTC',
    )
    target_pid = reader_conn.backend_pid
    assert isinstance(target_pid, int) and target_pid > 0

    sleep_result: dict[str, object] = {}

    def run_slow_query():
        try:
            reader_conn.query('SELECT pg_sleep(30)')
            sleep_result['status'] = 'completed_unexpectedly'
        except BaseException as exc:
            sleep_result['exc'] = exc

    worker = threading.Thread(target=run_slow_query, daemon=True)
    try:
        worker.start()

        with _pg_conn(PG_ADMIN_USER, PG_ADMIN_PASSWORD) as admin_conn:
            seen_active = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                rows = admin_conn.query(
                    f'SELECT pid, state, query FROM pg_stat_activity WHERE pid = {target_pid}'
                )
                if rows and rows[0].get('state') == 'active' and 'pg_sleep(30)' in (rows[0].get('query') or ''):
                    seen_active = True
                    break
                time.sleep(0.05)
            assert seen_active, 'Slow query was not observed as active in pg_stat_activity'

            cancel_started = time.monotonic()
            reader_conn.cancel()
            worker.join(timeout=3.0)
            cancel_elapsed = time.monotonic() - cancel_started
            assert not worker.is_alive(), 'Canceled query thread did not terminate within 3s'
            assert cancel_elapsed < 3.0

            exc = sleep_result.get('exc')
            assert isinstance(exc, PgError), f'Expected PgError(57014), got {sleep_result!r}'
            assert exc.code == '57014', f'Expected SQLSTATE 57014, got {exc.code!r}: {exc}'

            backend_inactive = False
            check_deadline = time.monotonic() + 3.0
            while time.monotonic() < check_deadline:
                rows_after = admin_conn.query(
                    f'SELECT pid, state FROM pg_stat_activity WHERE pid = {target_pid}'
                )
                if not rows_after or rows_after[0].get('state') != 'active':
                    backend_inactive = True
                    break
                time.sleep(0.05)
            assert backend_inactive, f'Backend PID {target_pid} remained active after cancellation'
    finally:
        reader_conn.close()

    evidence_report['tests']['test_statement_lock_timeout_and_active_backend_cancel'] = {
        'batch_id': batch_id,
        'statement_timeout_raised': True,
        'lock_timeout_raised': True,
        'canceled_backend_pid': target_pid,
        'cancel_elapsed_seconds': round(cancel_elapsed, 4),
        'cancel_sqlstate': '57014',
    }


def test_concurrent_inflight_pinned_query_vs_rollback_cas(evidence_report: dict):
    """Verify an in-flight pinned read on Batch B completes while rollback_cas switches readers to Batch A."""
    config = _make_pg_config()
    publisher = PgDauPublisher(config)
    wh = PgDauWarehouse(config)

    def make_batch_snapshot(tag: str, user_count: int) -> FrozenDwdSnapshot:
        u_rows = [
            {
                'user_id': f'u_rb_{tag}_{i}',
                'install_date': '2026-01-01',
                'install_channel_id': 'ch_1',
                'install_campaign_id': 'cmp_1',
                'region': 'CN',
            }
            for i in range(user_count)
        ]
        a_rows = [
            {
                'event_id': f'ev_rb_{tag}_{i}',
                'user_id': f'u_rb_{tag}_{i}',
                'dt': '2026-01-01',
                'drama_id': 'd_1',
                'event_type': 'play',
                'ingest_time': '2026-01-01T00:00:00Z',
            }
            for i in range(user_count)
        ]
        return _build_snapshot(u_rows, a_rows, f'v_rb_{tag}_{uuid.uuid4().hex[:6]}', data_as_of='2026-01-01')

    batch_a = f'stage1-rb-a-{uuid.uuid4().hex[:8]}'
    batch_b = f'stage1-rb-b-{uuid.uuid4().hex[:8]}'
    _publish_snapshot(publisher, make_batch_snapshot('a', 2), batch_a)
    _publish_snapshot(publisher, make_batch_snapshot('b', 3), batch_b)
    assert _active_batch_id() == batch_b

    dau_sql = "SELECT COUNT(DISTINCT user_id) AS value FROM dwd_activity WHERE dt BETWEEN '2026-01-01' AND '2026-01-01'"
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    with wh.read_snapshot() as pinned_snap:
        assert pinned_snap.current_batch() == batch_b

        def run_pinned():
            try:
                barrier.wait(timeout=10)
                results['pinned_rows'] = pinned_snap.query(
                    dau_sql,
                    timeout=5.0,
                    simulate_slow_seconds=0.8,
                )
            except BaseException as exc:
                results['pinned_exc'] = exc

        def run_rollback_and_unpinned():
            local_pub = PgDauPublisher(config)
            local_wh = PgDauWarehouse(config)
            try:
                barrier.wait(timeout=10)
                time.sleep(0.15)
                results['rollback'] = local_pub.rollback_cas(
                    batch_a,
                    expected_current_batch_id=batch_b,
                )
                results['concurrent_unpinned_rows'] = local_wh.query(dau_sql)
            except BaseException as exc:
                results['rollback_exc'] = exc

        t_reader = threading.Thread(target=run_pinned, daemon=True)
        t_rollback = threading.Thread(target=run_rollback_and_unpinned, daemon=True)
        t_reader.start()
        t_rollback.start()
        t_reader.join(timeout=15)
        t_rollback.join(timeout=15)
        assert not t_reader.is_alive() and not t_rollback.is_alive()

    assert 'pinned_exc' not in results, results.get('pinned_exc')
    assert 'rollback_exc' not in results, results.get('rollback_exc')
    assert results['pinned_rows'] == [{'value': 3}]
    assert results['concurrent_unpinned_rows'] == [{'value': 2}]
    assert _active_batch_id() == batch_a
    assert wh.query(dau_sql) == [{'value': 2}]

    evidence_report['tests']['test_concurrent_inflight_pinned_query_vs_rollback_cas'] = {
        'batch_a': batch_a,
        'batch_b': batch_b,
        'pinned_rows': results['pinned_rows'],
        'concurrent_unpinned_rows': results['concurrent_unpinned_rows'],
    }


def test_pg_dau_warehouse_internal_timer_auto_cancel(
    frozen_snapshot: FrozenDwdSnapshot,
    monkeypatch,
    evidence_report: dict,
):
    """Verify PgDauWarehouse.query()'s internal threading.Timer cancels an overrunning query."""
    config = _make_pg_config()
    publisher = PgDauPublisher(config)
    batch_id = f'stage1-timer-{uuid.uuid4().hex[:8]}'
    _publish_snapshot(publisher, frozen_snapshot, batch_id)
    wh = PgDauWarehouse(config)

    orig_execute = PgWireConnection.execute
    orig_cancel = PgWireConnection.cancel
    cancel_state: dict[str, object] = {'called': False, 'pid': None, 'stmt_timeout_overridden': False}

    def execute_bypass_stmt_timeout(self, sql: str, *args, **kwargs):
        if str(sql).strip().upper().startswith('SET LOCAL STATEMENT_TIMEOUT'):
            cancel_state['stmt_timeout_overridden'] = True
            return orig_execute(self, 'SET LOCAL statement_timeout = 10000', *args, **kwargs)
        return orig_execute(self, sql, *args, **kwargs)

    def spy_cancel(self):
        cancel_state['called'] = True
        cancel_state['pid'] = self.backend_pid
        return orig_cancel(self)

    monkeypatch.setattr(PgWireConnection, 'execute', execute_bypass_stmt_timeout)
    monkeypatch.setattr(PgWireConnection, 'cancel', spy_cancel)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        wh.query('SELECT pg_sleep(5)', timeout=0.2)
    elapsed = time.monotonic() - started

    assert cancel_state['stmt_timeout_overridden'] is True
    assert cancel_state['called'] is True
    assert isinstance(cancel_state['pid'], int) and cancel_state['pid'] > 0
    assert 0.5 <= elapsed < 1.5, f'Unexpected Timer cancel duration: {elapsed:.3f}s'

    with _pg_conn(PG_ADMIN_USER, PG_ADMIN_PASSWORD) as admin_conn:
        backend_inactive = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            rows = admin_conn.query(
                f"SELECT pid, state FROM pg_stat_activity WHERE pid = {int(cancel_state['pid'])}"
            )
            if not rows or rows[0].get('state') != 'active':
                backend_inactive = True
                break
            time.sleep(0.05)
        assert backend_inactive, f"Backend PID {cancel_state['pid']} remained active after Timer cancel"

    evidence_report['tests']['test_pg_dau_warehouse_internal_timer_auto_cancel'] = {
        'batch_id': batch_id,
        'backend_pid': cancel_state['pid'],
        'elapsed_seconds': round(elapsed, 4),
        'cancel_called': cancel_state['called'],
    }
