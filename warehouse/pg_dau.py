"""Stage 1 DAU PostgreSQL publisher, DuckDB reconciliation, and pinned reader adapter."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable, Iterable
import uuid

import sqlglot
from sqlglot import exp

from warehouse.equivalence import fingerprint
from warehouse.pg_wire import PgError, PgWireConnection, sql_literal

POINTER_NAME = 'dau_business_pg'
USER_COLUMNS = ('user_id', 'install_date', 'install_channel_id', 'install_campaign_id', 'region')
ACTIVITY_COLUMNS = ('event_id', 'user_id', 'dt', 'drama_id', 'event_type', 'ingest_time')
_ALLOWED_BATCH_TABLES = frozenset({'dwd_activity', 'dwd_users'})
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_CHUNK_SIZE = 500


class CasConflictError(RuntimeError):
    """Raised when an atomic compare-and-swap pointer update sees a concurrent change."""


class ValidationReconciliationError(RuntimeError):
    """Raised when a batch fails validation/reconciliation or cannot satisfy publish invariants."""


@dataclass(frozen=True)
class PgDauConfig:
    """Connection configuration and role credentials for Stage 1 DAU PostgreSQL."""

    host: str = '127.0.0.1'
    port: int = 55432
    database: str = 'dau_pilot'
    publisher_user: str = 'dau_publisher'
    publisher_password: str = 'stage1_pub_pw_local'
    reader_user: str = 'dau_reader'
    reader_password: str = 'stage1_read_pw_local'
    app_state_user: str = 'dau_app_state'
    app_state_password: str = 'stage1_app_pw_local'
    admin_user: str = 'dau_admin'
    admin_password: str = ''
    connect_timeout: float = 5.0

    @classmethod
    def from_env(cls) -> PgDauConfig:
        """Build configuration from PG_DAU_* environment variables with local pilot defaults."""
        defaults = cls()
        return cls(
            host=os.getenv('PG_DAU_HOST', defaults.host),
            port=int(os.getenv('PG_DAU_PORT', str(defaults.port))),
            database=os.getenv('PG_DAU_DATABASE', os.getenv('PG_DAU_DB', defaults.database)),
            publisher_user=os.getenv('PG_DAU_PUBLISHER_USER', defaults.publisher_user),
            publisher_password=os.getenv('PG_DAU_PUBLISHER_PASSWORD', defaults.publisher_password),
            reader_user=os.getenv('PG_DAU_READER_USER', defaults.reader_user),
            reader_password=os.getenv('PG_DAU_READER_PASSWORD', defaults.reader_password),
            app_state_user=os.getenv('PG_DAU_APP_STATE_USER', defaults.app_state_user),
            app_state_password=os.getenv('PG_DAU_APP_STATE_PASSWORD', defaults.app_state_password),
            admin_user=os.getenv('PG_DAU_ADMIN_USER', defaults.admin_user),
            admin_password=os.getenv('PG_DAU_ADMIN_PASSWORD', defaults.admin_password),
            connect_timeout=float(os.getenv('PG_DAU_CONNECT_TIMEOUT', str(defaults.connect_timeout))),
        )

    def connect(
        self,
        *,
        user: str,
        password: str,
        connect_timeout: float | None = None,
        timezone_name: str = 'UTC',
    ) -> PgWireConnection:
        """Open a wire-protocol connection using the given role credentials."""
        timeout = self.connect_timeout if connect_timeout is None else float(connect_timeout)
        return PgWireConnection.connect(
            host=self.host,
            port=self.port,
            database=self.database,
            user=user,
            password=password,
            connect_timeout=timeout,
            timezone=timezone_name,
        )

    def connect_publisher(self, *, connect_timeout: float | None = None) -> PgWireConnection:
        return self.connect(
            user=self.publisher_user,
            password=self.publisher_password,
            connect_timeout=connect_timeout,
        )

    def connect_reader(self, *, connect_timeout: float | None = None) -> PgWireConnection:
        return self.connect(
            user=self.reader_user,
            password=self.reader_password,
            connect_timeout=connect_timeout,
        )

    def connect_app_state(self, *, connect_timeout: float | None = None) -> PgWireConnection:
        return self.connect(
            user=self.app_state_user,
            password=self.app_state_password,
            connect_timeout=connect_timeout,
        )

    def connect_admin(self, *, connect_timeout: float | None = None) -> PgWireConnection:
        return self.connect(
            user=self.admin_user,
            password=self.admin_password,
            connect_timeout=connect_timeout,
        )


@dataclass(frozen=True)
class FrozenDwdSnapshot:
    """Canonical immutable snapshot of DAU-relevant DWD tables and fingerprints."""

    source_snapshot_version: str
    schema_version: str
    data_as_of: str
    users: list[dict]
    activity: list[dict]
    users_fingerprint: dict
    activity_fingerprint: dict
    users_partitions: dict[str, dict]
    activity_partitions: dict[str, dict]
    content_hash: str


def _iso_date(value: object) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        candidate = text[:10] if len(text) >= 10 and _ISO_DATE_RE.fullmatch(text[:10]) else text
        if _ISO_DATE_RE.fullmatch(candidate):
            return date.fromisoformat(candidate).isoformat()
    raise ValueError(f'Expected ISO date value, got {value!r}')


def _norm_optional_str(value: object) -> str | None:
    return None if value is None else str(value)


def _norm_ingest_time(value: object) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat()
        return value.isoformat()
    if value is None:
        raise ValueError('ingest_time cannot be None')
    return str(value)


def _normalize_user_row(row: dict) -> dict:
    return {
        'user_id': str(row['user_id']),
        'install_date': _iso_date(row['install_date']),
        'install_channel_id': _norm_optional_str(row.get('install_channel_id')),
        'install_campaign_id': _norm_optional_str(row.get('install_campaign_id')),
        'region': _norm_optional_str(row.get('region')),
    }


def _normalize_activity_row(row: dict) -> dict:
    return {
        'event_id': str(row['event_id']),
        'user_id': str(row['user_id']),
        'dt': _iso_date(row['dt']),
        'drama_id': str(row['drama_id']),
        'event_type': str(row['event_type']),
        'ingest_time': _norm_ingest_time(row['ingest_time']),
    }


def _partition_fingerprints(
    rows: list[dict],
    partition_col: str,
    columns: tuple[str, ...],
) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[str(row[partition_col])].append(row)
    return {
        part: fingerprint(grouped[part], list(columns))
        for part in sorted(grouped)
    }


def build_snapshot_from_rows(
    users: Iterable[dict],
    activity: Iterable[dict],
    source_snapshot_version: str,
    schema_version: str = 'clean_v1',
) -> FrozenDwdSnapshot:
    """Build a canonical FrozenDwdSnapshot from in-memory DWD user and activity rows."""
    if not source_snapshot_version:
        raise ValueError('source_snapshot_version must be non-empty')
    norm_users = sorted(
        (_normalize_user_row(r) for r in users),
        key=lambda r: (r['install_date'], r['user_id']),
    )
    norm_activity = sorted(
        (_normalize_activity_row(r) for r in activity),
        key=lambda r: (r['dt'], r['event_id']),
    )
    if norm_activity:
        data_as_of = max(r['dt'] for r in norm_activity)
    elif norm_users:
        data_as_of = max(r['install_date'] for r in norm_users)
    else:
        raise ValueError('Cannot build FrozenDwdSnapshot from empty users and activity')

    users_fp = fingerprint(norm_users, list(USER_COLUMNS))
    activity_fp = fingerprint(norm_activity, list(ACTIVITY_COLUMNS))
    users_parts = _partition_fingerprints(norm_users, 'install_date', USER_COLUMNS)
    activity_parts = _partition_fingerprints(norm_activity, 'dt', ACTIVITY_COLUMNS)

    content_payload = json.dumps(
        {
            'schema_version': schema_version,
            'data_as_of': data_as_of,
            'users_fingerprint': users_fp,
            'activity_fingerprint': activity_fp,
            'users_partitions': users_parts,
            'activity_partitions': activity_parts,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    content_hash = hashlib.sha256(content_payload).hexdigest()

    return FrozenDwdSnapshot(
        source_snapshot_version=str(source_snapshot_version),
        schema_version=str(schema_version),
        data_as_of=data_as_of,
        users=norm_users,
        activity=norm_activity,
        users_fingerprint=users_fp,
        activity_fingerprint=activity_fp,
        users_partitions=users_parts,
        activity_partitions=activity_parts,
        content_hash=content_hash,
    )


def load_frozen_dwd_snapshot(
    duckdb_path: str | Path,
    *,
    source_snapshot_version: str | None = None,
    schema_version: str = 'clean_v1',
) -> FrozenDwdSnapshot:
    """Load dwd_users and dwd_activity from a DuckDB file opened strictly read_only=True."""
    import duckdb

    path = Path(duckdb_path)
    version = source_snapshot_version or path.stem
    con = duckdb.connect(str(path), read_only=True)
    try:
        user_cur = con.execute(
            'SELECT user_id, install_date, install_channel_id, install_campaign_id, region '
            'FROM dwd_users ORDER BY install_date, user_id'
        )
        users = [dict(zip(USER_COLUMNS, row)) for row in user_cur.fetchall()]

        act_cur = con.execute(
            'SELECT event_id, user_id, dt, drama_id, event_type, ingest_time '
            'FROM dwd_activity ORDER BY dt, event_id'
        )
        activity = [dict(zip(ACTIVITY_COLUMNS, row)) for row in act_cur.fetchall()]
    finally:
        con.close()

    return build_snapshot_from_rows(
        users,
        activity,
        source_snapshot_version=version,
        schema_version=schema_version,
    )


def _compare_table_reconciliation(
    *,
    table_name: str,
    pk_col: str,
    partition_col: str,
    columns: tuple[str, ...],
    expected_rows: list[dict],
    expected_fp: dict,
    expected_parts: dict[str, dict],
    actual_rows: list[dict],
) -> tuple[dict, list[str]]:
    actual_fp = fingerprint(actual_rows, list(columns))
    actual_parts = _partition_fingerprints(actual_rows, partition_col, columns)

    expected_pks = {r[pk_col] for r in expected_rows}
    actual_pks = {r[pk_col] for r in actual_rows}
    missing_in_pg = sorted(expected_pks - actual_pks)
    extra_in_pg = sorted(actual_pks - expected_pks)

    partition_mismatches: dict[str, dict] = {}
    for part in sorted(set(expected_parts) | set(actual_parts)):
        exp_p = expected_parts.get(part)
        act_p = actual_parts.get(part)
        if exp_p != act_p:
            partition_mismatches[part] = {'expected': exp_p, 'actual': act_p}

    failures: list[str] = []
    if actual_fp['rows'] != expected_fp['rows']:
        failures.append(
            f"{table_name}: row count mismatch (expected {expected_fp['rows']}, actual {actual_fp['rows']})"
        )
    if actual_fp['sha256'] != expected_fp['sha256']:
        failures.append(
            f"{table_name}: fingerprint sha256 mismatch (expected {expected_fp['sha256']}, actual {actual_fp['sha256']})"
        )
    if missing_in_pg:
        failures.append(f'{table_name}: {len(missing_in_pg)} primary keys missing in PostgreSQL')
    if extra_in_pg:
        failures.append(f'{table_name}: {len(extra_in_pg)} extra primary keys in PostgreSQL')
    if partition_mismatches:
        failures.append(
            f'{table_name}: {len(partition_mismatches)} partition fingerprint mismatches ({sorted(partition_mismatches)[:10]})'
        )

    table_passed = not failures
    report = {
        'passed': table_passed,
        'expected_rows': expected_fp['rows'],
        'actual_rows': actual_fp['rows'],
        'expected_sha256': expected_fp['sha256'],
        'actual_sha256': actual_fp['sha256'],
        'missing_in_pg': missing_in_pg[:500],
        'extra_in_pg': extra_in_pg[:500],
        'missing_in_pg_count': len(missing_in_pg),
        'extra_in_pg_count': len(extra_in_pg),
        'partition_mismatches': partition_mismatches,
        'partition_count_expected': len(expected_parts),
        'partition_count_actual': len(actual_parts),
    }
    return report, failures


def reconcile_pg_batch_with_duckdb(
    pub_conn: PgWireConnection,
    batch_id: str,
    snapshot: FrozenDwdSnapshot,
) -> dict:
    """Read back staged PG rows for batch_id and reconcile rows, PKs, and SHA-256 fingerprints."""
    batch_lit = sql_literal(batch_id)
    pg_users_raw = pub_conn.query(
        'SELECT user_id, install_date, install_channel_id, install_campaign_id, region '
        f'FROM dau_biz.dwd_users WHERE batch_id = {batch_lit} '
        'ORDER BY install_date, user_id'
    )
    pg_activity_raw = pub_conn.query(
        'SELECT event_id, user_id, dt, drama_id, event_type, ingest_time '
        f'FROM dau_biz.dwd_activity WHERE batch_id = {batch_lit} '
        'ORDER BY dt, event_id'
    )

    pg_users = sorted(
        (_normalize_user_row(r) for r in pg_users_raw),
        key=lambda r: (r['install_date'], r['user_id']),
    )
    pg_activity = sorted(
        (_normalize_activity_row(r) for r in pg_activity_raw),
        key=lambda r: (r['dt'], r['event_id']),
    )

    users_report, users_failures = _compare_table_reconciliation(
        table_name='dwd_users',
        pk_col='user_id',
        partition_col='install_date',
        columns=USER_COLUMNS,
        expected_rows=snapshot.users,
        expected_fp=snapshot.users_fingerprint,
        expected_parts=snapshot.users_partitions,
        actual_rows=pg_users,
    )
    activity_report, activity_failures = _compare_table_reconciliation(
        table_name='dwd_activity',
        pk_col='event_id',
        partition_col='dt',
        columns=ACTIVITY_COLUMNS,
        expected_rows=snapshot.activity,
        expected_fp=snapshot.activity_fingerprint,
        expected_parts=snapshot.activity_partitions,
        actual_rows=pg_activity,
    )

    failures = [*users_failures, *activity_failures]
    return {
        'batch_id': batch_id,
        'source_snapshot_version': snapshot.source_snapshot_version,
        'schema_version': snapshot.schema_version,
        'data_as_of': snapshot.data_as_of,
        'passed': not failures,
        'dwd_users': users_report,
        'dwd_activity': activity_report,
        'failures': failures,
    }


def _bulk_insert_rows(
    conn: PgWireConnection,
    table_sql: str,
    columns: tuple[str, ...],
    batch_id: str,
    rows: list[dict],
) -> None:
    if not rows:
        return
    col_list = ', '.join(['batch_id', *columns])
    batch_lit = sql_literal(batch_id)
    for start in range(0, len(rows), _CHUNK_SIZE):
        chunk = rows[start : start + _CHUNK_SIZE]
        tuples_sql = []
        for row in chunk:
            vals = [batch_lit, *(sql_literal(row.get(c)) for c in columns)]
            tuples_sql.append('(' + ', '.join(vals) + ')')
        conn.execute(f'INSERT INTO {table_sql} ({col_list}) VALUES ' + ', '.join(tuples_sql))


def _corrupt_mode(corrupt_activity_fn: Callable) -> str:
    """Classify failure-injection callback signature as row-level or connection-level."""
    sig = inspect.signature(corrupt_activity_fn)
    positional = [
        p for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        return 'conn_batch'
    if len(positional) == 1 and positional[0].name in ('conn', 'pub_conn', 'connection'):
        return 'conn_only'
    return 'rows'


class PgDauPublisher:
    """Transactional staging, DuckDB reconciliation, CAS promotion/rollback, and GC for DAU."""

    def __init__(self, config: PgDauConfig | None = None) -> None:
        self.config = config or PgDauConfig.from_env()

    def stage_and_validate(
        self,
        snapshot: FrozenDwdSnapshot,
        batch_id: str | None = None,
        *,
        corrupt_activity_fn: Callable | None = None,
    ) -> tuple[str, dict]:
        """Stage a frozen DWD snapshot in PG and validate it via full DuckDB reconciliation."""
        resolved_batch_id = batch_id or (
            f"dau_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
        )
        if not isinstance(resolved_batch_id, str) or not resolved_batch_id or len(resolved_batch_id) > 200:
            raise ValueError('Invalid batch_id')

        activity_rows = list(snapshot.activity)
        post_insert_corrupt = None
        if corrupt_activity_fn is not None:
            mode = _corrupt_mode(corrupt_activity_fn)
            if mode == 'rows':
                result = corrupt_activity_fn([dict(r) for r in activity_rows])
                if result is not None:
                    activity_rows = list(result)
            else:
                post_insert_corrupt = (mode, corrupt_activity_fn)

        conn = self.config.connect_publisher()
        try:
            conn.execute('BEGIN')
            conn.execute(
                'INSERT INTO dau_biz.pg_batch_manifest '
                '(batch_id, source_snapshot_version, content_hash, schema_version, data_as_of, status) '
                f'VALUES ({sql_literal(resolved_batch_id)}, {sql_literal(snapshot.source_snapshot_version)}, '
                f'{sql_literal(snapshot.content_hash)}, {sql_literal(snapshot.schema_version)}, '
                f'{sql_literal(snapshot.data_as_of)}::date, \'staging\')'
            )

            _bulk_insert_rows(conn, 'dau_biz.dwd_users', USER_COLUMNS, resolved_batch_id, snapshot.users)
            _bulk_insert_rows(conn, 'dau_biz.dwd_activity', ACTIVITY_COLUMNS, resolved_batch_id, activity_rows)

            if post_insert_corrupt is not None:
                mode, fn = post_insert_corrupt
                if mode == 'conn_batch':
                    fn(conn, resolved_batch_id)
                else:
                    fn(conn)

            report = reconcile_pg_batch_with_duckdb(conn, resolved_batch_id, snapshot)
            final_status = 'validated' if report['passed'] else 'failed'
            conn.execute(
                'UPDATE dau_biz.pg_batch_manifest '
                f'SET status = {sql_literal(final_status)}, '
                f'reconcile_report = {sql_literal(report)}::jsonb, '
                'updated_at = now() '
                f'WHERE batch_id = {sql_literal(resolved_batch_id)}'
            )

            if not report['passed']:
                event_details = {
                    'source_snapshot_version': snapshot.source_snapshot_version,
                    'failures': report['failures'],
                    'dwd_users': {
                        'expected_rows': report['dwd_users']['expected_rows'],
                        'actual_rows': report['dwd_users']['actual_rows'],
                    },
                    'dwd_activity': {
                        'expected_rows': report['dwd_activity']['expected_rows'],
                        'actual_rows': report['dwd_activity']['actual_rows'],
                    },
                }
                conn.execute(
                    'INSERT INTO dau_biz.pg_publish_events '
                    '(pointer_name, event_type, from_batch_id, to_batch_id, actor, details) '
                    f'VALUES ({sql_literal(POINTER_NAME)}, \'fail_validation\', NULL, '
                    f'{sql_literal(resolved_batch_id)}, {sql_literal(self.config.publisher_user)}, '
                    f'{sql_literal(event_details)}::jsonb)'
                )

            conn.execute('COMMIT')
            return resolved_batch_id, report
        except Exception:
            try:
                conn.execute('ROLLBACK')
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def promote_cas(
        self,
        batch_id: str,
        expected_old_batch_id: str | None,
        *,
        actor: str = 'dau_publisher',
    ) -> dict:
        """Atomically promote a validated batch to active using compare-and-swap."""
        conn = self.config.connect_publisher()
        try:
            conn.execute('BEGIN')
            ptr_rows = conn.query(
                'SELECT pointer_name, active_batch_id, previous_batch_id '
                'FROM dau_biz.pg_active_pointer '
                f'WHERE pointer_name = {sql_literal(POINTER_NAME)} FOR UPDATE'
            )
            if not ptr_rows:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(f'Active pointer {POINTER_NAME!r} missing')
            if ptr_rows[0]['active_batch_id'] != expected_old_batch_id:
                conn.execute('ROLLBACK')
                raise CasConflictError(
                    f'CAS conflict promoting {batch_id!r}: expected active_batch_id={expected_old_batch_id!r}'
                )

            manifests = conn.query(
                'SELECT batch_id, status, data_as_of, source_snapshot_version, content_hash, schema_version, reconcile_report '
                'FROM dau_biz.pg_batch_manifest '
                f'WHERE batch_id = {sql_literal(batch_id)} FOR UPDATE'
            )
            if not manifests:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(f'Batch {batch_id!r} does not exist in manifest')
            manifest = manifests[0]
            if manifest['status'] != 'validated':
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(
                    f"Batch {batch_id!r} has status {manifest['status']!r}; only 'validated' batches may be promoted"
                )
            reconcile_report = manifest.get('reconcile_report')
            if not isinstance(reconcile_report, dict) or reconcile_report.get('passed') is not True:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(f'Batch {batch_id!r} does not have a passing reconciliation report')

            conn.execute(
                "UPDATE dau_biz.pg_batch_manifest SET status = 'published', updated_at = now() "
                f'WHERE batch_id = {sql_literal(batch_id)}'
            )

            updated = conn.query(
                'UPDATE dau_biz.pg_active_pointer '
                'SET previous_batch_id = active_batch_id, '
                f'active_batch_id = {sql_literal(batch_id)}, '
                'updated_at = now(), '
                f'updated_by = {sql_literal(actor)} '
                f'WHERE pointer_name = {sql_literal(POINTER_NAME)} '
                f'AND active_batch_id IS NOT DISTINCT FROM {sql_literal(expected_old_batch_id)} '
                'RETURNING pointer_name, active_batch_id, previous_batch_id, updated_at, updated_by'
            )
            if not updated:
                conn.execute('ROLLBACK')
                raise CasConflictError(
                    f'CAS conflict promoting {batch_id!r}: expected active_batch_id={expected_old_batch_id!r}'
                )

            ptr = updated[0]
            details = {
                'source_snapshot_version': manifest['source_snapshot_version'],
                'schema_version': manifest['schema_version'],
                'data_as_of': _iso_date(manifest['data_as_of']),
                'content_hash': manifest['content_hash'],
            }
            conn.execute(
                'INSERT INTO dau_biz.pg_publish_events '
                '(pointer_name, event_type, from_batch_id, to_batch_id, actor, details) '
                f'VALUES ({sql_literal(POINTER_NAME)}, \'promote\', {sql_literal(ptr["previous_batch_id"])}, '
                f'{sql_literal(batch_id)}, {sql_literal(actor)}, {sql_literal(details)}::jsonb)'
            )
            conn.execute('COMMIT')
            return {
                'pointer_name': ptr['pointer_name'],
                'active_batch_id': ptr['active_batch_id'],
                'previous_batch_id': ptr['previous_batch_id'],
                'data_as_of': _iso_date(manifest['data_as_of']),
                'source_snapshot_version': manifest['source_snapshot_version'],
                'updated_by': ptr['updated_by'],
            }
        except Exception:
            try:
                conn.execute('ROLLBACK')
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def rollback_cas(
        self,
        target_batch_id: str | None = None,
        *,
        expected_current_batch_id: str | None = None,
        actor: str = 'dau_publisher',
    ) -> dict:
        """Atomically roll back the active pointer to a previously published, intact batch."""
        conn = self.config.connect_publisher()
        try:
            conn.execute('BEGIN')
            ptr_rows = conn.query(
                'SELECT pointer_name, active_batch_id, previous_batch_id '
                'FROM dau_biz.pg_active_pointer '
                f'WHERE pointer_name = {sql_literal(POINTER_NAME)} FOR UPDATE'
            )
            if not ptr_rows:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(f'Active pointer {POINTER_NAME!r} missing')
            ptr_row = ptr_rows[0]

            resolved_expected = (
                ptr_row['active_batch_id'] if expected_current_batch_id is None else expected_current_batch_id
            )
            if ptr_row['active_batch_id'] != resolved_expected:
                conn.execute('ROLLBACK')
                raise CasConflictError(
                    f"CAS conflict during rollback: expected active_batch_id={resolved_expected!r}, "
                    f"actual={ptr_row['active_batch_id']!r}"
                )

            resolved_target = ptr_row['previous_batch_id'] if target_batch_id is None else target_batch_id
            if not resolved_target:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError('No target_batch_id or previous_batch_id available for rollback')
            if resolved_target == resolved_expected:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(
                    f'Rollback target {resolved_target!r} is already the active batch'
                )

            lock_ids = sorted({bid for bid in (resolved_target, resolved_expected) if bid})
            lock_in = ', '.join(sql_literal(bid) for bid in lock_ids)
            locked_rows = conn.query(
                'SELECT batch_id, status, data_as_of, source_snapshot_version, content_hash, schema_version, reconcile_report '
                'FROM dau_biz.pg_batch_manifest '
                f'WHERE batch_id IN ({lock_in}) '
                'ORDER BY batch_id FOR UPDATE'
            )
            by_id = {r['batch_id']: r for r in locked_rows}
            if resolved_target not in by_id:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(f'Rollback target batch {resolved_target!r} not found in manifest')
            target_manifest = by_id[resolved_target]
            if target_manifest['status'] not in ('published', 'rolled_back'):
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(
                    f"Rollback target {resolved_target!r} has status {target_manifest['status']!r}"
                )
            reconcile_report = target_manifest.get('reconcile_report')
            if not isinstance(reconcile_report, dict) or reconcile_report.get('passed') is not True:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(
                    f'Rollback target {resolved_target!r} lacks passing reconciliation report'
                )

            presence = conn.query(
                'SELECT ('
                f'EXISTS (SELECT 1 FROM dau_biz.dwd_users WHERE batch_id = {sql_literal(resolved_target)}) '
                f'OR EXISTS (SELECT 1 FROM dau_biz.dwd_activity WHERE batch_id = {sql_literal(resolved_target)})'
                ') AS has_rows'
            )
            if not presence or not presence[0]['has_rows']:
                conn.execute('ROLLBACK')
                raise ValidationReconciliationError(
                    f'Rollback target {resolved_target!r} has no retained DWD rows in PostgreSQL'
                )

            updated = conn.query(
                'UPDATE dau_biz.pg_active_pointer '
                'SET previous_batch_id = active_batch_id, '
                f'active_batch_id = {sql_literal(resolved_target)}, '
                'updated_at = now(), '
                f'updated_by = {sql_literal(actor)} '
                f'WHERE pointer_name = {sql_literal(POINTER_NAME)} '
                f'AND active_batch_id IS NOT DISTINCT FROM {sql_literal(resolved_expected)} '
                'RETURNING pointer_name, active_batch_id, previous_batch_id, updated_at, updated_by'
            )
            if not updated:
                conn.execute('ROLLBACK')
                raise CasConflictError(
                    f'CAS conflict rolling back to {resolved_target!r}: expected active_batch_id={resolved_expected!r}'
                )
            new_ptr = updated[0]

            conn.execute(
                "UPDATE dau_biz.pg_batch_manifest SET status = 'published', updated_at = now() "
                f'WHERE batch_id = {sql_literal(resolved_target)}'
            )
            if resolved_expected is not None:
                conn.execute(
                    "UPDATE dau_biz.pg_batch_manifest SET status = 'rolled_back', updated_at = now() "
                    f'WHERE batch_id = {sql_literal(resolved_expected)}'
                )

            details = {
                'source_snapshot_version': target_manifest['source_snapshot_version'],
                'schema_version': target_manifest['schema_version'],
                'data_as_of': _iso_date(target_manifest['data_as_of']),
                'expected_current_batch_id': resolved_expected,
            }
            conn.execute(
                'INSERT INTO dau_biz.pg_publish_events '
                '(pointer_name, event_type, from_batch_id, to_batch_id, actor, details) '
                f'VALUES ({sql_literal(POINTER_NAME)}, \'rollback\', {sql_literal(resolved_expected)}, '
                f'{sql_literal(resolved_target)}, {sql_literal(actor)}, {sql_literal(details)}::jsonb)'
            )
            conn.execute('COMMIT')
            return {
                'pointer_name': new_ptr['pointer_name'],
                'active_batch_id': new_ptr['active_batch_id'],
                'previous_batch_id': new_ptr['previous_batch_id'],
                'data_as_of': _iso_date(target_manifest['data_as_of']),
                'source_snapshot_version': target_manifest['source_snapshot_version'],
                'updated_by': new_ptr['updated_by'],
            }
        except Exception:
            try:
                conn.execute('ROLLBACK')
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def gc_retired_batches(
        self,
        *,
        retention_seconds: int = 0,
        target_batch_id: str | None = None,
    ) -> dict:
        """Delete DWD rows for non-active, non-previous, unleased batches past retention."""
        if retention_seconds < 0:
            raise ValueError('retention_seconds must be non-negative')

        conn = self.config.connect_publisher()
        try:
            conn.execute('BEGIN')
            ptr_rows = conn.query(
                'SELECT active_batch_id, previous_batch_id '
                'FROM dau_biz.pg_active_pointer '
                f'WHERE pointer_name = {sql_literal(POINTER_NAME)} FOR SHARE'
            )
            protected: set[str] = set()
            if ptr_rows:
                for col in ('active_batch_id', 'previous_batch_id'):
                    val = ptr_rows[0].get(col)
                    if val is not None:
                        protected.add(val)

            conn.execute('DELETE FROM dau_biz.pg_inflight_leases WHERE expires_at <= now()')
            leased_rows = conn.query(
                'SELECT DISTINCT batch_id FROM dau_biz.pg_inflight_leases WHERE expires_at > now()'
            )
            leased_batches = {r['batch_id'] for r in leased_rows}

            if target_batch_id is not None:
                candidates = conn.query(
                    'SELECT batch_id, status, EXTRACT(EPOCH FROM (now() - updated_at)) AS age_seconds '
                    'FROM dau_biz.pg_batch_manifest '
                    f"WHERE batch_id = {sql_literal(target_batch_id)} "
                    "AND status IN ('published', 'rolled_back', 'failed') "
                    'ORDER BY batch_id FOR UPDATE'
                )
            else:
                candidates = conn.query(
                    'SELECT batch_id, status, EXTRACT(EPOCH FROM (now() - updated_at)) AS age_seconds '
                    'FROM dau_biz.pg_batch_manifest '
                    "WHERE status IN ('published', 'rolled_back', 'failed') "
                    'ORDER BY batch_id FOR UPDATE'
                )

            deleted_batches: list[str] = []
            skipped_leased: list[str] = []
            skipped_protected: list[str] = []

            for row in candidates:
                bid = row['batch_id']
                if bid in protected:
                    skipped_protected.append(bid)
                    continue
                if bid in leased_batches:
                    skipped_leased.append(bid)
                    continue
                age_seconds = float(row['age_seconds']) if row.get('age_seconds') is not None else 0.0
                if retention_seconds > 0 and age_seconds < retention_seconds:
                    continue

                act_tag, _ = conn.execute(
                    f'DELETE FROM dau_biz.dwd_activity WHERE batch_id = {sql_literal(bid)}'
                )
                usr_tag, _ = conn.execute(
                    f'DELETE FROM dau_biz.dwd_users WHERE batch_id = {sql_literal(bid)}'
                )
                conn.execute(
                    "UPDATE dau_biz.pg_batch_manifest SET status = 'retired', updated_at = now() "
                    f'WHERE batch_id = {sql_literal(bid)}'
                )
                details = {
                    'retention_seconds': retention_seconds,
                    'previous_status': row['status'],
                    'dwd_activity_delete_tag': act_tag,
                    'dwd_users_delete_tag': usr_tag,
                }
                conn.execute(
                    'INSERT INTO dau_biz.pg_publish_events '
                    '(pointer_name, event_type, from_batch_id, to_batch_id, actor, details) '
                    f'VALUES ({sql_literal(POINTER_NAME)}, \'gc\', {sql_literal(bid)}, NULL, '
                    f'{sql_literal(self.config.publisher_user)}, {sql_literal(details)}::jsonb)'
                )
                deleted_batches.append(bid)

            conn.execute('COMMIT')
            return {
                'deleted_batches': deleted_batches,
                'skipped_leased': skipped_leased,
                'skipped_protected': skipped_protected,
            }
        except Exception:
            try:
                conn.execute('ROLLBACK')
            except Exception:
                pass
            raise
        finally:
            conn.close()


def rewrite_sql_for_pinned_batch(sql: str, batch_id: str) -> str:
    """Rewrite dwd_activity/dwd_users references in a Spark SQL AST to pinned PG views."""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError('SQL query must be a non-empty string')
    if not isinstance(batch_id, str) or not batch_id:
        raise ValueError('batch_id must be a non-empty string')

    statements = sqlglot.parse(sql, read='spark')
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError('Read-only SELECT query required')
    tree = statements[0]
    if tree.find(exp.Into) is not None:
        raise ValueError('Read-only SELECT query required')

    ctes = {node.alias_or_name.lower() for node in tree.find_all(exp.CTE)}
    batch_lit = sql_literal(batch_id)

    for table in list(tree.find_all(exp.Table)):
        if table.db or table.catalog:
            raise ValueError(f'Qualified table reference not allowed: {table.sql()}')
        table_name = table.name.lower()
        if table_name in ctes:
            continue
        if table_name not in _ALLOWED_BATCH_TABLES:
            raise ValueError(f'Unsupported table for Stage 1 DAU PostgreSQL: {table_name!r}')

        view_name = 'v_published_dwd_activity' if table_name == 'dwd_activity' else 'v_published_dwd_users'
        cols_csv = (
            'event_id, user_id, dt, drama_id, event_type, ingest_time'
            if table_name == 'dwd_activity'
            else 'user_id, install_date, install_channel_id, install_campaign_id, region'
        )
        alias_name = table.alias or table.name
        sub_select = sqlglot.parse_one(
            f'SELECT {cols_csv} FROM dau_biz.{view_name} WHERE batch_id = {batch_lit}',
            read='postgres',
        )
        subquery = exp.Subquery(
            this=sub_select,
            alias=exp.TableAlias(this=exp.to_identifier(alias_name)),
        )
        table.replace(subquery)

    return tree.sql(dialect='postgres')


def _normalize_output_value(value: object) -> object:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


class _PinnedPgSnapshotView:
    """Lease-pinned Warehouse view yielded by `PgDauWarehouse.read_snapshot()`."""

    def __init__(self, warehouse: 'PgDauWarehouse', lease: dict | None, status_meta: dict | None) -> None:
        self._warehouse = warehouse
        self._lease = lease
        self._status_meta = status_meta
        self.storage = warehouse.storage

    def current_batch(self) -> str | None:
        return str(self._lease['batch_id']) if self._lease and self._lease.get('batch_id') else None

    def status(self) -> dict | None:
        return dict(self._status_meta) if self._status_meta is not None else None

    def inspect_freshness_and_quality(self, metric_id: str, start: str, end: str, *, expected_as_of: str | None = None) -> dict:
        meta = self.status()
        if not meta or not meta.get('data_as_of'):
            return {'status': 'quality_failed', 'reason': 'no_published_snapshot', 'stale_tables': {}, 'missing_partitions': {}, 'failed_rules': ['no_published_snapshot'], 'latest_build_failed': False, 'quality_warnings': []}
        asof = str(meta['data_as_of'])
        target_end = max(end, expected_as_of) if expected_as_of else end
        if asof < target_end:
            return {'status': 'delayed', 'stale_tables': {'dwd_activity': asof}, 'missing_partitions': {}, 'failed_rules': [], 'latest_build_failed': False, 'quality_warnings': []}
        return {'status': 'ok', 'stale_tables': {}, 'missing_partitions': {}, 'failed_rules': [], 'latest_build_failed': False, 'quality_warnings': []}

    def query(
        self,
        sql: str,
        timeout: float = 10,
        max_rows: int = 100,
        max_bytes: int = 1000000,
        guarded: bool = False,
        deadline_seconds: float | None = None,
        lock_timeout_ms: int | None = None,
        simulate_slow_seconds: float | None = None,
    ) -> list[dict]:
        return self._warehouse.query(
            sql,
            timeout=timeout,
            max_rows=max_rows,
            max_bytes=max_bytes,
            guarded=guarded,
            deadline_seconds=deadline_seconds,
            pinned_lease=self._lease,
            lock_timeout_ms=lock_timeout_ms,
            simulate_slow_seconds=simulate_slow_seconds,
        )

    def __enter__(self) -> '_PinnedPgSnapshotView':
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._lease and self._lease.get('lease_id'):
            try:
                self._warehouse.release_pinned_lease(str(self._lease['lease_id']))
            except Exception:
                pass
        return False


class PgDauWarehouse:
    """Read-only Warehouse adapter reading pinned published DAU batches from PostgreSQL."""

    storage = 'postgres'

    def __init__(self, config: PgDauConfig | None = None) -> None:
        self.config = config or PgDauConfig.from_env()
        self.storage = 'postgres'

    def status(self) -> dict | None:
        """Return active snapshot metadata for workflows/API, or None if unpublished."""
        conn = self.config.connect_reader()
        try:
            rows = conn.query(
                'SELECT pointer_name, active_batch_id, previous_batch_id, '
                'data_as_of, source_snapshot_version, schema_version, updated_at '
                'FROM dau_biz.v_active_dau_pointer '
                f'WHERE pointer_name = {sql_literal(POINTER_NAME)}'
            )
        finally:
            conn.close()

        if not rows or rows[0].get('active_batch_id') is None:
            return None
        row = rows[0]
        return {
            'version': row['active_batch_id'],
            'batch_id': row['active_batch_id'],
            'data_as_of': _iso_date(row['data_as_of']),
            'storage': self.storage,
            'source_snapshot_version': row['source_snapshot_version'],
            'schema_version': row['schema_version'],
        }

    def inspect_freshness_and_quality(self, metric_id: str, start: str, end: str, *, expected_as_of: str | None = None) -> dict:
        meta = self.status()
        if not meta or not meta.get('data_as_of'):
            return {'status': 'quality_failed', 'reason': 'no_published_snapshot', 'stale_tables': {}, 'missing_partitions': {}, 'failed_rules': ['no_published_snapshot'], 'latest_build_failed': False, 'quality_warnings': []}
        asof = str(meta['data_as_of'])
        target_end = max(end, expected_as_of) if expected_as_of else end
        if asof < target_end:
            return {'status': 'delayed', 'stale_tables': {'dwd_activity': asof}, 'missing_partitions': {}, 'failed_rules': [], 'latest_build_failed': False, 'quality_warnings': []}
        return {'status': 'ok', 'stale_tables': {}, 'missing_partitions': {}, 'failed_rules': [], 'latest_build_failed': False, 'quality_warnings': []}

    def current_batch(self) -> str | None:
        """Return active batch_id if a batch is currently published, else None."""
        snap = self.status()
        return str(snap['batch_id']) if snap and snap.get('batch_id') else None

    def read_snapshot(self, ttl_seconds: int = 60, owner: str = 'dau_reader') -> _PinnedPgSnapshotView:
        """Context manager returning an atomically lease-pinned snapshot view matching Warehouse API."""
        try:
            lease = self.acquire_pinned_lease(ttl_seconds=ttl_seconds, owner=owner)
        except PgError as exc:
            if 'No active DAU batch published' in str(exc):
                return _PinnedPgSnapshotView(self, None, None)
            raise
        pinned_meta = {
            'version': lease['batch_id'],
            'batch_id': lease['batch_id'],
            'data_as_of': lease['data_as_of'],
            'storage': self.storage,
            'source_snapshot_version': lease.get('source_snapshot_version'),
            'schema_version': lease.get('schema_version'),
        }
        return _PinnedPgSnapshotView(self, lease, pinned_meta)

    def acquire_pinned_lease(self, ttl_seconds: int = 60, owner: str = 'dau_reader') -> dict:
        """Acquire an in-flight lease pinning the current active batch against GC."""
        if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0 or ttl_seconds > 3600:
            raise ValueError('ttl_seconds must be an integer between 1 and 3600')
        conn = self.config.connect_reader()
        try:
            rows = conn.query(
                'SELECT lease_id, batch_id, data_as_of, source_snapshot_version, schema_version '
                f'FROM dau_biz.acquire_dau_lease({int(ttl_seconds)}, {sql_literal(str(owner))})'
            )
        finally:
            conn.close()
        if not rows:
            raise RuntimeError('acquire_dau_lease returned no rows')
        row = rows[0]
        return {
            'lease_id': row['lease_id'],
            'batch_id': row['batch_id'],
            'data_as_of': _iso_date(row['data_as_of']),
            'source_snapshot_version': row.get('source_snapshot_version'),
            'schema_version': row.get('schema_version'),
        }

    def release_pinned_lease(self, lease_id: str) -> bool:
        """Release a previously acquired in-flight lease."""
        if not isinstance(lease_id, str) or not lease_id:
            raise ValueError('lease_id must be a non-empty string')
        conn = self.config.connect_reader()
        try:
            rows = conn.query(
                f'SELECT dau_biz.release_dau_lease({sql_literal(lease_id)}) AS released'
            )
        finally:
            conn.close()
        return bool(rows[0]['released']) if rows else False

    @staticmethod
    def rewrite_sql_for_pinned_batch(sql: str, batch_id: str) -> str:
        """Rewrite dwd_activity/dwd_users table references to pinned PG views."""
        return rewrite_sql_for_pinned_batch(sql, batch_id)

    def query(
        self,
        sql: str,
        timeout: float = 10,
        max_rows: int = 100,
        max_bytes: int = 1000000,
        guarded: bool = False,
        deadline_seconds: float | None = None,
        pinned_lease: dict | None = None,
        lock_timeout_ms: int | None = None,
        simulate_slow_seconds: float | None = None,
    ) -> list[dict]:
        """Execute a read-only SQL query against a pinned published batch in PostgreSQL."""
        del guarded  # Rewriter independently validates read-only SELECT and allowed DAU tables.
        overall_deadline = (
            time.monotonic() + float(deadline_seconds)
            if deadline_seconds is not None
            else None
        )
        effective_timeout = float(timeout)
        if deadline_seconds is not None:
            effective_timeout = min(effective_timeout, float(deadline_seconds))
        if (
            not math.isfinite(effective_timeout)
            or effective_timeout <= 0
            or max_rows < 1
            or max_bytes < 1
        ):
            raise ValueError('Query limits must be positive')
        if lock_timeout_ms is not None and (
            isinstance(lock_timeout_ms, bool) or int(lock_timeout_ms) <= 0
        ):
            raise ValueError('lock_timeout_ms must be positive')
        if simulate_slow_seconds is not None and (
            not math.isfinite(float(simulate_slow_seconds)) or float(simulate_slow_seconds) < 0
        ):
            raise ValueError('simulate_slow_seconds must be finite and non-negative')

        if pinned_lease is None:
            lease = self.acquire_pinned_lease(
                ttl_seconds=max(60, int(math.ceil(effective_timeout)) + 30),
                owner=self.config.reader_user,
            )
            owns_lease = True
        else:
            if not isinstance(pinned_lease, dict) or not pinned_lease.get('batch_id'):
                raise ValueError('pinned_lease must contain a non-empty batch_id')
            lease = pinned_lease
            owns_lease = False

        conn: PgWireConnection | None = None
        timer: threading.Timer | None = None
        cancelled = threading.Event()
        conn_closed = threading.Event()

        try:
            if overall_deadline is not None and time.monotonic() >= overall_deadline:
                raise TimeoutError('Whole query deadline exceeded')

            pg_sql = rewrite_sql_for_pinned_batch(sql, str(lease['batch_id']))

            remaining = (
                overall_deadline - time.monotonic()
                if overall_deadline is not None
                else effective_timeout
            )
            if remaining <= 0:
                raise TimeoutError('Whole query deadline exceeded')
            bounded_timeout = min(effective_timeout, remaining)

            conn = self.config.connect_reader(
                connect_timeout=min(self.config.connect_timeout, bounded_timeout),
            )
            conn.set_socket_timeout(bounded_timeout + 2.0)

            def _cancel_inflight() -> None:
                if conn_closed.is_set() or conn is None:
                    return
                cancelled.set()
                try:
                    conn.cancel()
                except Exception:
                    pass

            remaining = (
                overall_deadline - time.monotonic()
                if overall_deadline is not None
                else bounded_timeout
            )
            if remaining <= 0:
                raise TimeoutError('Whole query deadline exceeded')
            bounded_timeout = min(bounded_timeout, remaining)
            conn.set_socket_timeout(bounded_timeout + 2.0)
            stmt_timeout_ms = max(1, int(math.ceil(bounded_timeout * 1000)))

            conn.execute('BEGIN READ ONLY')
            conn.execute("SET LOCAL TIME ZONE 'UTC'")
            conn.execute(f'SET LOCAL statement_timeout = {stmt_timeout_ms}')
            if lock_timeout_ms is not None:
                conn.execute(f'SET LOCAL lock_timeout = {int(lock_timeout_ms)}')

            timer = threading.Timer(bounded_timeout + 0.5, _cancel_inflight)
            timer.daemon = True
            timer.start()

            try:
                if simulate_slow_seconds is not None and float(simulate_slow_seconds) > 0:
                    conn.execute(f'SELECT pg_sleep({float(simulate_slow_seconds)})')
                raw_rows = conn.query(pg_sql, max_rows=max_rows + 1)
                if cancelled.is_set() or (
                    overall_deadline is not None and time.monotonic() > overall_deadline
                ):
                    raise TimeoutError('Query timeout exceeded')
                conn.execute('COMMIT')
            except PgError as exc:
                if exc.code in ('57014', '55P03') or cancelled.is_set():
                    raise TimeoutError(str(exc)) from exc
                raise

            if len(raw_rows) > max_rows:
                raise ValueError('Result row limit exceeded')
            normalized = [
                {k: _normalize_output_value(v) for k, v in row.items()}
                for row in raw_rows
            ]
            if len(json.dumps(normalized, ensure_ascii=False).encode('utf-8')) > max_bytes:
                raise ValueError('Result byte limit exceeded')
            return normalized
        finally:
            conn_closed.set()
            if timer is not None:
                timer.cancel()
                if timer.ident is not None:
                    timer.join(timeout=1)
            if conn is not None:
                conn.close()
            if owns_lease and lease.get('lease_id'):
                try:
                    self.release_pinned_lease(str(lease['lease_id']))
                except Exception:
                    pass
