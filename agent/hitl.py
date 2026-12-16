"""Minimal SQLite-backed Human-in-the-Loop (HITL) case store.

Persists only minimal sanitized metadata (never full prompts, credentials, SQL, or unauthorized metrics).
Supports strict per-owner idempotency and owner-only read isolation.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from agent.auth import allowed_metric
from metrics.catalog import catalog

ALLOWED_REASON_CODES = frozenset({'explicit_user_handoff', 'evidence_conflict'})
ALLOWED_ROUTES = frozenset({'hitl', 'rag', 'combined'})
ALLOWED_STATUSES = frozenset({'pending'})

_SHA256_HEX_RE = re.compile(r'^[0-9a-f]{64}$')


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with different HITL case content."""

    status_code = 409


class HITLRecordCorruptedError(ValueError):
    """Raised when persisted HITL case metadata or digest is corrupted."""


def hitl_content_sha256(reason_code: str, route: str, metric: str | None) -> str:
    """Compute canonical SHA-256 hex digest matching PG application_state byte-for-byte."""
    return hashlib.sha256(json.dumps([1, reason_code, route, metric]).encode()).hexdigest()


def normalize_idempotency_key(value: str | None) -> str | None:
    """Validate an optional caller-supplied idempotency key."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('幂等键必须是字符串')
    cleaned = value.strip()
    if not cleaned:
        raise ValueError('幂等键不能为空')
    if len(cleaned) > 128:
        raise ValueError('幂等键长度不能超过 128')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError('幂等键包含非法控制字符')
    return cleaned


def validate_hitl_metric_input(principal, metric: object) -> str | None:
    """Validate caller-supplied HITL metric against catalog and principal RBAC."""
    if metric is None:
        return None
    if not isinstance(metric, str):
        raise PermissionError('无权访问或创建该指标的人工介入记录')
    if not metric.strip() or metric != metric.strip():
        raise PermissionError('无权访问或创建该指标的人工介入记录')
    if metric not in catalog or not allowed_metric(principal, metric):
        raise PermissionError('无权访问或创建该指标的人工介入记录')
    return metric


def _public_case(row: sqlite3.Row | dict) -> dict:
    return {
        'case_id': row['case_id'],
        'status': row['status'],
        'reason_code': row['reason_code'],
        'route': row['route'],
        'metric': row['metric'],
        'owner': row['owner'],
        'created_at': row['created_at'],
        'updated_at': row['updated_at'],
    }


def authorize_hitl_case_row(row: sqlite3.Row | dict, principal) -> dict:
    """Validate HITL row integrity, owner isolation, and current metric RBAC."""
    try:
        case_id = row['case_id']
        owner = row['owner']
        status = row['status']
        reason_code = row['reason_code']
        route = row['route']
        metric = row['metric']
        created_at = row['created_at']
        updated_at = row['updated_at']
    except (KeyError, IndexError, TypeError):
        raise HITLRecordCorruptedError('人工介入记录元数据已损坏') from None

    if not isinstance(owner, str) or not owner.strip():
        raise HITLRecordCorruptedError('人工介入记录元数据已损坏')

    principal_user_id = getattr(principal, 'user_id', None)
    if not isinstance(principal_user_id, str) or not principal_user_id or owner != principal_user_id:
        raise PermissionError('无权访问该人工介入记录')

    if (
        not isinstance(case_id, str)
        or not case_id.strip()
        or not isinstance(status, str)
        or status not in ALLOWED_STATUSES
        or not isinstance(reason_code, str)
        or reason_code not in ALLOWED_REASON_CODES
        or not isinstance(route, str)
        or route not in ALLOWED_ROUTES
        or created_at is None
        or updated_at is None
    ):
        raise HITLRecordCorruptedError('人工介入记录元数据已损坏')

    if metric is not None:
        if not isinstance(metric, str):
            raise HITLRecordCorruptedError('人工介入记录元数据已损坏')
        if (
            not metric.strip()
            or metric != metric.strip()
            or metric not in catalog
            or not allowed_metric(principal, metric)
        ):
            raise PermissionError('无权访问该人工介入记录')

    return _public_case(row)


def verify_existing_hitl_replay(row: sqlite3.Row | dict, principal, expected_hash: str) -> dict:
    """Authorize an existing HITL case row first, verify stored hash integrity, then compare expected_hash."""
    public_case = authorize_hitl_case_row(row, principal)

    try:
        stored_hash = row['content_sha256']
    except (KeyError, IndexError, TypeError):
        raise HITLRecordCorruptedError('人工介入记录元数据已损坏') from None

    recomputed_hash = hitl_content_sha256(
        public_case['reason_code'],
        public_case['route'],
        public_case['metric'],
    )
    if stored_hash is not None:
        if not isinstance(stored_hash, str) or not _SHA256_HEX_RE.fullmatch(stored_hash):
            raise HITLRecordCorruptedError('人工介入记录摘要已损坏')
        if not hmac.compare_digest(stored_hash, recomputed_hash):
            raise HITLRecordCorruptedError('人工介入记录摘要与内容不一致')

    if not isinstance(expected_hash, str) or not hmac.compare_digest(recomputed_hash, expected_hash):
        raise IdempotencyConflictError('同一幂等键已用于不同工单内容')

    return public_case


class HITLStore:
    """Minimal HITL persistence with atomic (owner, idempotency_key) deduplication."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def _connect(self, *, manual_tx: bool = False):
        con = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None if manual_tx else '',
            check_same_thread=False,
        )
        con.row_factory = sqlite3.Row
        try:
            con.execute('PRAGMA busy_timeout = 30000')
            yield con
        finally:
            con.close()

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect(manual_tx=True) as con:
                mode_row = con.execute('PRAGMA journal_mode').fetchone()
                if mode_row is None or str(mode_row[0]).casefold() != 'wal':
                    con.execute('PRAGMA journal_mode = WAL')
                con.execute('BEGIN IMMEDIATE')
                try:
                    con.execute(
                        '''
                        CREATE TABLE IF NOT EXISTS hitl_cases (
                            case_id TEXT PRIMARY KEY,
                            owner TEXT NOT NULL,
                            role TEXT NOT NULL,
                            idempotency_key TEXT NOT NULL,
                            content_sha256 TEXT,
                            status TEXT NOT NULL,
                            reason_code TEXT NOT NULL,
                            route TEXT NOT NULL,
                            metric TEXT,
                            created_at REAL NOT NULL,
                            updated_at REAL NOT NULL,
                            UNIQUE(owner, idempotency_key)
                        )
                        '''
                    )
                    con.execute(
                        '''
                        CREATE INDEX IF NOT EXISTS idx_hitl_cases_owner_created
                            ON hitl_cases(owner, created_at)
                        '''
                    )
                    cols = {row['name'] for row in con.execute('PRAGMA table_info(hitl_cases)').fetchall()}
                    if 'content_sha256' not in cols:
                        con.execute('ALTER TABLE hitl_cases ADD COLUMN content_sha256 TEXT')
                    con.execute('COMMIT')
                except Exception:
                    if con.in_transaction:
                        con.execute('ROLLBACK')
                    raise

    def create_or_get(
        self,
        principal,
        *,
        idempotency_key: str | None = None,
        reason_code: str,
        route: str,
        metric: str | None = None,
    ) -> tuple[dict, bool]:
        """Create a pending HITL case or return the existing case for (owner, idempotency_key)."""
        if not isinstance(reason_code, str) or reason_code not in ALLOWED_REASON_CODES:
            raise ValueError(f'Unsupported HITL reason_code: {reason_code!r}')
        if not isinstance(route, str) or route not in ALLOWED_ROUTES:
            raise ValueError(f'Unsupported HITL route: {route!r}')

        normalized_key = normalize_idempotency_key(idempotency_key)
        effective_key = normalized_key if normalized_key is not None else f'auto:{uuid.uuid4().hex}'
        safe_metric = validate_hitl_metric_input(principal, metric)
        content_hash = hitl_content_sha256(reason_code, route, safe_metric)

        now = time.time()
        candidate_id = f'hitl_{uuid.uuid4().hex[:16]}'

        with self._lock:
            with self._connect(manual_tx=True) as con:
                con.execute('BEGIN IMMEDIATE')
                try:
                    cur = con.execute(
                        '''
                        INSERT OR IGNORE INTO hitl_cases (
                            case_id, owner, role, idempotency_key, content_sha256, status,
                            reason_code, route, metric, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ''',
                        (
                            candidate_id,
                            principal.user_id,
                            principal.role,
                            effective_key,
                            content_hash,
                            'pending',
                            reason_code,
                            route,
                            safe_metric,
                            now,
                            now,
                        ),
                    )
                    inserted = cur.rowcount == 1
                    existing = con.execute(
                        'SELECT * FROM hitl_cases WHERE owner = ? AND idempotency_key = ?',
                        (principal.user_id, effective_key),
                    ).fetchone()
                    con.execute('COMMIT')
                except Exception:
                    if con.in_transaction:
                        con.execute('ROLLBACK')
                    raise

        if existing is None:
            raise RuntimeError('Failed to persist or reload HITL case')
        if inserted:
            return _public_case(existing), False
        return verify_existing_hitl_replay(existing, principal, content_hash), True

    def get_case(self, case_id: str, principal) -> dict | None:
        """Fetch a single HITL case strictly enforcing owner isolation and metadata integrity."""
        if not isinstance(case_id, str) or not case_id.strip():
            return None
        with self._connect() as con:
            row = con.execute(
                'SELECT * FROM hitl_cases WHERE case_id = ?',
                (case_id.strip(),),
            ).fetchone()
        if row is None:
            return None
        return authorize_hitl_case_row(row, principal)

    def count_cases(self, *, owner: str | None = None) -> int:
        """Return total persisted HITL case count (optionally filtered by owner)."""
        with self._connect() as con:
            if owner is None:
                row = con.execute('SELECT COUNT(*) AS cnt FROM hitl_cases').fetchone()
            else:
                row = con.execute('SELECT COUNT(*) AS cnt FROM hitl_cases WHERE owner = ?', (owner,)).fetchone()
        return int(row['cnt']) if row is not None else 0
