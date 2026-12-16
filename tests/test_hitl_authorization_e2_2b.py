"""E2-2B HITL authorization, idempotency conflict, SQLite migration, and dual-backend parity tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
import uuid

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from agent.api import create_app
from agent.application_state import PgApplicationState
from agent.auth import Principal
from agent.hitl import HITLStore
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.ingestion import canonical, generate_corpus, sha
from agent.knowledge.service import KnowledgeService
from agent.knowledge.store import IndexStore
from agent.workflows import default_registry
from warehouse.engine import Warehouse

ROOT = Path(__file__).resolve().parents[1]

_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_LEGACY_HITL_SCHEMA = '''
CREATE TABLE IF NOT EXISTS hitl_cases (
    case_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    role TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    route TEXT NOT NULL,
    metric TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(owner, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_hitl_cases_owner_created
    ON hitl_cases(owner, created_at);
'''


def _expected_content_sha256(reason_code: str, route: str, metric: str | None) -> str:
    return hashlib.sha256(json.dumps([1, reason_code, route, metric]).encode()).hexdigest()


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().casefold()
    return normalized in {'127.0.0.1', '::1', 'localhost'} or normalized.startswith('127.')


@pytest.fixture(autouse=True)
def offline_env_and_network_guard(monkeypatch):
    """Enforce strict offline flags and intercept non-loopback network calls."""
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setenv('LLM_ALLOW_LIVE', '0')
    monkeypatch.setenv('GEMINI_ALLOW_LIVE', '0')
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_PAID', '0')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_GEMINI', '0')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_SILICONFLOW', '0')
    monkeypatch.delenv('STAGE2_APP_DSN', raising=False)
    monkeypatch.delenv('STAGE2_SQLITE_ROLLBACK', raising=False)
    monkeypatch.delenv('DRAMA_AUTH_CONFIG', raising=False)
    monkeypatch.delenv('AGENT_ROUTING_ENABLED', raising=False)

    external_attempts: list[tuple[str, str]] = []
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection

    def _guard_addr(sock, address, kind: str):
        unix_family = getattr(socket, 'AF_UNIX', None)
        if unix_family is not None and sock.family == unix_family:
            return
        if isinstance(address, tuple) and address:
            if _is_loopback_host(address[0]):
                return
        external_attempts.append((kind, repr(address)))
        raise RuntimeError(f'Outbound network blocked in offline test: {address!r}')

    def guarded_connect(self, address):
        _guard_addr(self, address, 'socket.connect')
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        _guard_addr(self, address, 'socket.connect_ex')
        return orig_connect_ex(self, address)

    def guarded_create_connection(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) and address else None
        if not _is_loopback_host(host):
            external_attempts.append(('socket.create_connection', repr(address)))
            raise RuntimeError(f'Outbound network blocked in offline test: {address!r}')
        return orig_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, 'connect', guarded_connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', guarded_connect_ex)
    monkeypatch.setattr(socket, 'create_connection', guarded_create_connection)

    yield external_attempts

    assert external_attempts == [], f'Unexpected external network attempts: {external_attempts}'


@pytest.fixture(scope='module')
def shared_offline_assets(tmp_path_factory):
    """Build one temporary DuckDB snapshot and one temporary synthetic knowledge index."""
    base = tmp_path_factory.mktemp('e2_2b_offline_assets')
    corpus_dir = base / 'corpus'
    generate_corpus(ROOT, corpus_dir, variants=1)
    manifest = json.loads((corpus_dir / 'manifest.json').read_bytes())
    doc = {
        'doc_id': 'e2-2b-sup-dau',
        'version': 1,
        'status': 'current',
        'roles': ['admin', 'content', 'finance'],
        'metric': None,
        'facts': {},
        'text': 'synthetic_e2_2b_supplemental_marker',
        'source_type': 'supplemental',
        'valid_from': '2026-01-01',
        'valid_to': None,
    }
    raw = canonical(doc)
    (corpus_dir / 'e2-2b-sup-dau.json').write_bytes(raw)
    manifest['files']['e2-2b-sup-dau.json'] = sha(raw)
    (corpus_dir / 'manifest.json').write_bytes(canonical(manifest))

    embedder = FakeEmbedding()
    store = IndexStore(base / 'knowledge_index', ROOT, embedder, corpus_dir)
    index_id = store.build()
    service = KnowledgeService(store, clock=lambda: '2026-01-05')
    try:
        yield {
            'index_id': index_id,
            'service': service,
        }
    finally:
        service.close()


def _auth_header(token_or_role: str = 'content', *, raw_token: bool = False) -> dict[str, str]:
    token = token_or_role if raw_token else f'demo-{token_or_role}'
    return {'Authorization': f'Bearer {token}'}


def _write_auth_config(path: Path, entries: list[tuple[str, str, str]]) -> None:
    """Write DRAMA_AUTH_CONFIG and ensure mtime_ns advances monotonically on Windows."""
    prev_mtime_ns = path.stat().st_mtime_ns if path.exists() else None
    payload = {
        'credentials': [
            {
                'sha256': hashlib.sha256(token.encode()).hexdigest(),
                'user_id': user_id,
                'role': role,
            }
            for token, user_id, role in entries
        ]
    }
    path.write_text(json.dumps(payload), encoding='utf-8')
    if prev_mtime_ns is not None:
        st = path.stat()
        if st.st_mtime_ns <= prev_mtime_ns:
            os.utime(path, ns=(st.st_atime_ns, prev_mtime_ns + 10_000_000))


def _split_sql_csv(text: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_quote = False
    for ch in text:
        if ch == "'":
            in_quote = not in_quote
            cur.append(ch)
        elif ch == ',' and not in_quote:
            parts.append(''.join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append(''.join(cur).strip())
    return parts


class _MockPgCursor:
    def __init__(self, rows: list[dict] | None = None):
        self._rows = rows or []

    def fetchone(self):
        return dict(self._rows[0]) if self._rows else None

    def fetchall(self):
        return [dict(r) for r in self._rows]


class _MockPgConn:
    def __init__(self, pool: _MockPgPool):
        self._pool = pool

    def execute(self, sql: str, params=()):
        return self._pool._execute(sql, params)


class _MockPgPool:
    """In-memory psycopg_pool duck-type backing real PgApplicationState SQL paths."""

    def __init__(self):
        self._lock = threading.RLock()
        self.sessions: dict[str, dict] = {}
        self.requests: dict[str, dict] = {}
        self.traces: dict[str, dict] = {}
        self.hitl_cases: dict[str, dict] = {}
        self.hitl_events: list[dict] = []
        self.fail_hitl_read_exc: Exception | None = None
        self.fail_hitl_write_exc: Exception | None = None

    @contextmanager
    def connection(self):
        yield _MockPgConn(self)

    def close(self):
        return None

    def _find_by_idem(self, owner: str, operation: str, idempotency_key: str) -> dict | None:
        for row in self.hitl_cases.values():
            if (
                row.get('owner') == owner
                and row.get('operation') == operation
                and row.get('idempotency_key') == idempotency_key
            ):
                return row
        return None

    def _execute(self, sql: str, params=()):
        norm = ' '.join(sql.split())
        low = norm.casefold()
        params = tuple(params or ())
        with self._lock:
            # --- sessions ---
            if low.startswith('select owner, plan') and 'from app_state.sessions' in low:
                sid = params[0]
                row = self.sessions.get(sid)
                return _MockPgCursor([row] if row is not None else [])
            if low.startswith('select plan from app_state.sessions'):
                sid, owner = params
                row = self.sessions.get(sid)
                if row is not None and row['owner'] == owner:
                    return _MockPgCursor([{'plan': row['plan']}])
                return _MockPgCursor([])
            if low.startswith('insert into app_state.sessions'):
                sid, owner, updated = params
                if sid not in self.sessions:
                    self.sessions[sid] = {
                        'owner': owner,
                        'plan': {},
                        'updated': updated.timestamp() if hasattr(updated, 'timestamp') else float(updated),
                    }
                    return _MockPgCursor([{'plan': {}}]) if 'returning plan' in low else _MockPgCursor()
                return _MockPgCursor()
            if low.startswith('update app_state.sessions'):
                plan, updated, sid, owner = params
                row = self.sessions.get(sid)
                if row is not None and row['owner'] == owner:
                    row['plan'] = plan
                    row['updated'] = updated.timestamp() if hasattr(updated, 'timestamp') else float(updated)
                return _MockPgCursor()

            # --- requests ---
            if low.startswith('update app_state.requests') and "status='outcome_unknown'" in low:
                completed_at, sid, owner, now_ts = params
                for req in self.requests.values():
                    if (
                        req['session_id'] == sid
                        and req['owner'] == owner
                        and req['status'] == 'running'
                        and req['lease_until'] <= now_ts
                    ):
                        req['status'] = 'outcome_unknown'
                        req['completed_at'] = completed_at
                return _MockPgCursor()
            if low.startswith('insert into app_state.requests'):
                rid, sid, owner, created, lease_until = params
                for req in self.requests.values():
                    if req['session_id'] == sid and req['status'] == 'running':
                        return _MockPgCursor([])
                self.requests[rid] = {
                    'id': rid,
                    'session_id': sid,
                    'owner': owner,
                    'status': 'running',
                    'created_at': created,
                    'lease_until': lease_until,
                }
                return _MockPgCursor([{'id': rid}])
            if low.startswith('update app_state.requests') and 'returning id' in low:
                status, completed_at, rid, sid, owner, now_ts = params
                req = self.requests.get(rid)
                if (
                    req is None
                    or req['session_id'] != sid
                    or req['owner'] != owner
                    or req['status'] != 'running'
                    or req['lease_until'] <= now_ts
                ):
                    return _MockPgCursor([])
                req['status'] = status
                req['completed_at'] = completed_at
                return _MockPgCursor([{'id': rid}])

            # --- traces ---
            if low.startswith('insert into app_state.traces'):
                tid, owner, payload, created = params
                self.traces[tid] = {'owner': owner, 'payload': payload, 'created': created}
                return _MockPgCursor()
            if low.startswith('select owner, payload from app_state.traces'):
                tid = params[0]
                row = self.traces.get(tid)
                return _MockPgCursor([row] if row is not None else [])

            # --- hitl_cases ---
            if 'insert into app_state.hitl_cases' in low:
                if self.fail_hitl_write_exc is not None:
                    raise self.fail_hitl_write_exc
                m = re.search(
                    r'insert into app_state\.hitl_cases\s*\(([^)]+)\)\s*values\s*\((.+?)\)\s*on conflict',
                    norm,
                    re.I,
                )
                assert m is not None, f'Unrecognized INSERT SQL: {norm}'
                cols = [c.strip() for c in m.group(1).split(',')]
                val_tokens = _split_sql_csv(m.group(2))
                assert len(cols) == len(val_tokens), (cols, val_tokens)
                p_iter = iter(params)
                record = {}
                for col, tok in zip(cols, val_tokens):
                    if tok == '%s':
                        record[col] = next(p_iter)
                    elif tok.startswith("'") and tok.endswith("'"):
                        record[col] = tok[1:-1]
                    elif tok.upper() == 'NULL':
                        record[col] = None
                    else:
                        raise AssertionError(f'Unsupported SQL token {tok!r} in {norm}')
                existing = self._find_by_idem(
                    record['owner'],
                    record.get('operation', 'open_case'),
                    record['idempotency_key'],
                )
                if existing is not None:
                    return _MockPgCursor([])
                self.hitl_cases[record['case_id']] = record
                return _MockPgCursor([record])

            if 'insert into app_state.hitl_events' in low:
                if self.fail_hitl_write_exc is not None:
                    raise self.fail_hitl_write_exc
                self.hitl_events.append({'params': params, 'sql': norm})
                return _MockPgCursor()

            if 'from app_state.hitl_cases' in low and 'where' in low:
                if self.fail_hitl_read_exc is not None:
                    raise self.fail_hitl_read_exc
                if 'case_id' in low:
                    case_id = params[0]
                    row = self.hitl_cases.get(case_id)
                    return _MockPgCursor([row] if row is not None else [])
                if 'owner' in low and 'idempotency_key' in low:
                    if len(params) == 3:
                        owner, operation, key = params
                    else:
                        owner, key = params
                        operation = 'open_case'
                    row = self._find_by_idem(owner, operation, key)
                    return _MockPgCursor([row] if row is not None else [])

            raise AssertionError(f'Unhandled mock PG SQL: {norm} params={params!r}')


def _make_pg_state() -> tuple[PgApplicationState, _MockPgPool]:
    pool = _MockPgPool()
    state = PgApplicationState.__new__(PgApplicationState)
    state._jsonb = lambda v: v
    state._pool = pool
    return state, pool


def _make_store(backend: str, tmp_path: Path):
    if backend == 'sqlite':
        return HITLStore(tmp_path / 'hitl.sqlite'), None
    if backend == 'pg_mock':
        return _make_pg_state()
    raise ValueError(backend)


def _make_backend_app(
    backend: str,
    tmp_path: Path,
    shared_assets: dict,
    *,
    conflicting_rag: bool = False,
):
    app_root = tmp_path / f'app_{backend}'
    app_root.mkdir(parents=True, exist_ok=True)
    wh = Warehouse(app_root, storage='local')
    wh.build(profile='smoke', batch_id='e2-2b-smoke-v1')

    def retriever(query, principal, k=5):
        real = shared_assets['service'].retrieve(query, principal, k)
        if not conflicting_rag:
            return real
        auth_chunk = next(
            c for c in real['chunks']
            if c.get('metric') == 'dau' and c.get('source_type') == 'authoritative'
        )
        alt_chunk = json.loads(json.dumps(auth_chunk))
        alt_chunk['chunk_id'] = 'conflict-dau-chunk-e2-2b'
        alt_chunk['paragraph'] = 'metrics/m1.yaml:alt:e2_2b'
        alt_chunk['facts']['definition'] = '冲突候选口径：仅统计付费播放用户数'
        patched = dict(real)
        patched['chunks'] = [auth_chunk, alt_chunk] + [
            c for c in real['chunks'] if c['chunk_id'] != auth_chunk['chunk_id']
        ]
        return patched

    pg_state = None
    pg_pool = None
    if backend == 'pg_mock':
        pg_state, pg_pool = _make_pg_state()

    app = create_app(
        root=app_root,
        storage='local',
        routing_enabled=True,
        knowledge_retriever=retriever,
        workflow_registry=default_registry(),
        application_state=pg_state,
    )
    return app, pg_pool


def _inject_case_row(
    backend: str,
    store,
    pg_pool: _MockPgPool | None,
    *,
    case_id: str,
    owner: str,
    role: str = 'finance',
    idempotency_key: str | None = None,
    status: str = 'pending',
    reason_code: str = 'explicit_user_handoff',
    route: str = 'hitl',
    metric: object = 'dau',
    content_sha256: object = 'VALID',
) -> str:
    key = idempotency_key or f'auto:{uuid.uuid4().hex}'
    if content_sha256 == 'VALID':
        sha_val: object = _expected_content_sha256(reason_code, route, metric if isinstance(metric, str) or metric is None else None)
    else:
        sha_val = content_sha256

    if backend == 'sqlite':
        now = time.time()
        con = sqlite3.connect(store.db_path)
        try:
            cols = {r[1] for r in con.execute('PRAGMA table_info(hitl_cases)').fetchall()}
            with con:
                if 'content_sha256' in cols:
                    con.execute(
                        '''
                        INSERT INTO hitl_cases (
                            case_id, owner, role, idempotency_key, content_sha256,
                            status, reason_code, route, metric, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ''',
                        (case_id, owner, role, key, sha_val, status, reason_code, route, metric, now, now),
                    )
                else:
                    if content_sha256 not in ('VALID', None):
                        raise AssertionError('content_sha256 column missing before E2-2B migration')
                    con.execute(
                        '''
                        INSERT INTO hitl_cases (
                            case_id, owner, role, idempotency_key,
                            status, reason_code, route, metric, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ''',
                        (case_id, owner, role, key, status, reason_code, route, metric, now, now),
                    )
        finally:
            con.close()
    else:
        assert pg_pool is not None
        now_dt = datetime.now(timezone.utc)
        pg_pool.hitl_cases[case_id] = {
            'case_id': case_id,
            'owner': owner,
            'operation': 'open_case',
            'idempotency_key': key,
            'content_sha256': sha_val,
            'status': status,
            'reason_code': reason_code,
            'route': route,
            'metric': metric,
            'created_at': now_dt,
            'updated_at': now_dt,
        }
    return case_id


def _create_legacy_sqlite_db(db_path: Path, rows: list[dict]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        with con:
            con.executescript(_LEGACY_HITL_SCHEMA)
            for row in rows:
                con.execute(
                    '''
                    INSERT INTO hitl_cases (
                        case_id, owner, role, idempotency_key, status,
                        reason_code, route, metric, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''',
                    (
                        row['case_id'],
                        row['owner'],
                        row.get('role', 'content'),
                        row['idempotency_key'],
                        row.get('status', 'pending'),
                        row.get('reason_code', 'explicit_user_handoff'),
                        row.get('route', 'hitl'),
                        row.get('metric', 'dau'),
                        row.get('created_at', 1700000000.0),
                        row.get('updated_at', 1700000000.0),
                    ),
                )
    finally:
        con.close()


def _assert_is_conflict_exc(exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        assert exc.status_code == 409
    else:
        assert isinstance(exc, ValueError)
        assert getattr(exc, 'status_code', 409) == 409


def _assert_no_content_sha256(obj: object, expected_hash: str | None = None) -> None:
    serialized = json.dumps(obj, ensure_ascii=False, default=str)
    assert 'content_sha256' not in serialized
    if expected_hash is not None:
        assert expected_hash not in serialized


def _setup_dynamic_auth_app(
    backend: str,
    tmp_path: Path,
    shared_assets: dict,
    monkeypatch,
    entries: list[tuple[str, str, str]],
):
    auth_cfg = tmp_path / 'auth.json'
    _write_auth_config(auth_cfg, entries)
    monkeypatch.setenv('DRAMA_AUTH_CONFIG', str(auth_cfg))
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '0')
    app, pg_pool = _make_backend_app(backend, tmp_path, shared_assets)
    return app, pg_pool, auth_cfg


# ===========================================================================
# A. 工单读取 (01–11)
# ===========================================================================

@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_01_read_owner_authorized_metric(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    with TestClient(app) as client:
        for role, question, expected_metric in [
            ('content', '请转人工处理 日活异常', 'dau'),
            ('finance', '请转人工处理 gross_pay 异常', 'gross_pay'),
        ]:
            create_resp = client.post(
                '/ask',
                headers=_auth_header(role),
                json={'question': question},
            )
            assert create_resp.status_code == 200
            created = create_resp.json()
            assert created['behavior'] == 'hitl'
            case_id = created['case_id']

            owner_principal = Principal(f'demo-{role}', role)
            stored = store.get_case(case_id, owner_principal)
            assert stored is not None
            assert set(stored) == {'case_id', 'status', 'reason_code', 'route', 'metric', 'owner', 'created_at', 'updated_at'}
            assert stored['metric'] == expected_metric
            _assert_no_content_sha256(stored)

            read_resp = client.get(f'/hitl/{case_id}', headers=_auth_header(role))
            assert read_resp.status_code == 200
            body = read_resp.json()
            assert body['case_id'] == case_id
            assert body['metric'] == expected_metric
            assert body['owner'] == f'demo-{role}'
            _assert_no_content_sha256(body)


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_02_read_non_admin_cross_owner_forbidden(backend, tmp_path, shared_offline_assets, monkeypatch):
    entries = [
        ('tok-c1', 'u-content-1', 'content'),
        ('tok-c2', 'u-content-2', 'content'),
        ('tok-ads', 'u-ads', 'ads'),
    ]
    app, _, _ = _setup_dynamic_auth_app(backend, tmp_path, shared_offline_assets, monkeypatch, entries)
    store = app.state.hitl_store
    with TestClient(app) as client:
        case_id = client.post(
            '/ask',
            headers=_auth_header('tok-c1', raw_token=True),
            json={'question': '请转人工处理 日活异常'},
        ).json()['case_id']

        for other_tok, other_uid, other_role in [('tok-c2', 'u-content-2', 'content'), ('tok-ads', 'u-ads', 'ads')]:
            with pytest.raises(PermissionError):
                store.get_case(case_id, Principal(other_uid, other_role))
            resp = client.get(f'/hitl/{case_id}', headers=_auth_header(other_tok, raw_token=True))
            assert resp.status_code == 403


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_03_read_admin_cross_owner_forbidden(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    with TestClient(app) as client:
        case_id = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '请转人工处理 日活异常'},
        ).json()['case_id']

        with pytest.raises(PermissionError):
            store.get_case(case_id, Principal('demo-admin', 'admin'))
        resp = client.get(f'/hitl/{case_id}', headers=_auth_header('admin'))
        assert resp.status_code == 403


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_04_read_role_downgrade_forbidden(backend, tmp_path, shared_offline_assets, monkeypatch):
    tok = 'tok-switch-04'
    uid = 'u-switch-04'
    app, _, auth_cfg = _setup_dynamic_auth_app(
        backend, tmp_path, shared_offline_assets, monkeypatch, [(tok, uid, 'finance')]
    )
    store = app.state.hitl_store
    with TestClient(app) as client:
        case_id = client.post(
            '/ask',
            headers=_auth_header(tok, raw_token=True),
            json={'question': '请转人工处理 gross_pay 异常'},
        ).json()['case_id']
        assert client.get(f'/hitl/{case_id}', headers=_auth_header(tok, raw_token=True)).status_code == 200

        _write_auth_config(auth_cfg, [(tok, uid, 'content')])
        with pytest.raises(PermissionError):
            store.get_case(case_id, Principal(uid, 'content'))
        resp = client.get(f'/hitl/{case_id}', headers=_auth_header(tok, raw_token=True))
        assert resp.status_code == 403


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_05_read_role_upgrade_restores_access(backend, tmp_path, shared_offline_assets, monkeypatch):
    tok = 'tok-switch-05'
    uid = 'u-switch-05'
    app, _, auth_cfg = _setup_dynamic_auth_app(
        backend, tmp_path, shared_offline_assets, monkeypatch, [(tok, uid, 'finance')]
    )
    store = app.state.hitl_store
    with TestClient(app) as client:
        case_id = client.post(
            '/ask',
            headers=_auth_header(tok, raw_token=True),
            json={'question': '请转人工处理 gross_pay 异常'},
        ).json()['case_id']

        _write_auth_config(auth_cfg, [(tok, uid, 'content')])
        assert client.get(f'/hitl/{case_id}', headers=_auth_header(tok, raw_token=True)).status_code == 403
        with pytest.raises(PermissionError):
            store.get_case(case_id, Principal(uid, 'content'))

        _write_auth_config(auth_cfg, [(tok, uid, 'finance')])
        restored = store.get_case(case_id, Principal(uid, 'finance'))
        assert restored is not None and restored['metric'] == 'gross_pay'
        resp = client.get(f'/hitl/{case_id}', headers=_auth_header(tok, raw_token=True))
        assert resp.status_code == 200
        assert resp.json()['metric'] == 'gross_pay'


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_06_read_unknown_metric_in_db_forbidden(backend, tmp_path, shared_offline_assets):
    app, pg_pool = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    case_id = _inject_case_row(
        backend, store, pg_pool,
        case_id='hitl_unknown_metric_06',
        owner='demo-admin',
        role='admin',
        metric='unknown_metric_xyz',
    )
    with pytest.raises(PermissionError):
        store.get_case(case_id, Principal('demo-admin', 'admin'))
    with TestClient(app) as client:
        resp = client.get(f'/hitl/{case_id}', headers=_auth_header('admin'))
        assert resp.status_code == 403


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
@pytest.mark.parametrize('bad_metric', ['', '   '])
def test_07_empty_and_whitespace_metric_fail_closed(backend, bad_metric, tmp_path, shared_offline_assets):
    app, pg_pool = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    owner = Principal('demo-finance', 'finance')

    with pytest.raises((PermissionError, ValueError)):
        store.create_or_get(
            owner,
            idempotency_key=f'bad-metric-{len(bad_metric)}',
            reason_code='explicit_user_handoff',
            route='hitl',
            metric=bad_metric,
        )

    case_id = _inject_case_row(
        backend, store, pg_pool,
        case_id=f'hitl_blank_metric_{len(bad_metric)}',
        owner='demo-finance',
        role='finance',
        metric=bad_metric,
    )
    with pytest.raises(PermissionError):
        store.get_case(case_id, owner)
    with TestClient(app) as client:
        resp = client.get(f'/hitl/{case_id}', headers=_auth_header('finance'))
        assert resp.status_code == 403


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_08_read_legal_none_metric_owner_ok_others_forbidden(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    with TestClient(app) as client:
        case_id = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '请转人工介入'},
        ).json()['case_id']

        owner_rec = store.get_case(case_id, Principal('demo-content', 'content'))
        assert owner_rec is not None and owner_rec['metric'] is None
        assert client.get(f'/hitl/{case_id}', headers=_auth_header('content')).status_code == 200

        for other_role in ('ads', 'admin'):
            with pytest.raises(PermissionError):
                store.get_case(case_id, Principal(f'demo-{other_role}', other_role))
            assert client.get(f'/hitl/{case_id}', headers=_auth_header(other_role)).status_code == 403


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_09_read_invalid_metric_type_fail_closed(backend, tmp_path, shared_offline_assets):
    app, pg_pool = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    owner = Principal('demo-admin', 'admin')
    bad_values = ['123', b'\x00\x01'] if backend == 'sqlite' else [123, ['dau'], {'m': 1}]

    with TestClient(app) as client:
        for idx, bad_val in enumerate(bad_values):
            case_id = _inject_case_row(
                backend, store, pg_pool,
                case_id=f'hitl_bad_type_{idx}',
                owner='demo-admin',
                role='admin',
                metric=bad_val,
            )
            with pytest.raises((PermissionError, ValueError, TypeError)):
                store.get_case(case_id, owner)
            resp = client.get(f'/hitl/{case_id}', headers=_auth_header('admin'))
            assert resp.status_code in (403, 503)


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_10_read_nonexistent_case_not_found(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    assert store.get_case('hitl_does_not_exist_10', Principal('demo-content', 'content')) is None
    with TestClient(app) as client:
        resp = client.get('/hitl/hitl_does_not_exist_10', headers=_auth_header('content'))
        assert resp.status_code == 404


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_11_read_db_storage_error_returns_503(backend, tmp_path, shared_offline_assets, monkeypatch):
    app, pg_pool = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    if backend == 'sqlite':
        def broken_connect(*args, **kwargs):
            raise sqlite3.OperationalError('unable to open database file')

        monkeypatch.setattr(store, '_connect', broken_connect)
    else:
        assert pg_pool is not None
        pg_pool.fail_hitl_read_exc = RuntimeError('pg pool connection failed')

    with TestClient(app) as client:
        resp = client.get('/hitl/hitl_any_case_11', headers=_auth_header('content'))
        assert resp.status_code == 503


# ===========================================================================
# B. 幂等重放 (12–22)
# ===========================================================================

@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_12_idempotent_same_owner_key_content_replays(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    owner = Principal('demo-content', 'content')

    c1, d1 = store.create_or_get(
        owner, idempotency_key='idem-12-store', reason_code='explicit_user_handoff', route='hitl', metric='dau'
    )
    c2, d2 = store.create_or_get(
        owner, idempotency_key='idem-12-store', reason_code='explicit_user_handoff', route='hitl', metric='dau'
    )
    assert d1 is False and d2 is True
    assert c1['case_id'] == c2['case_id']

    with TestClient(app) as client:
        r1 = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-12-api'},
            json={'question': '请转人工处理 日活异常'},
        )
        r2 = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-12-api'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert r1.status_code == 200 and r2.status_code == 200
        b1, b2 = r1.json(), r2.json()
        assert b1['deduplicated'] is False
        assert b2['deduplicated'] is True
        assert b1['case_id'] == b2['case_id']


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_13_idempotent_conflict_different_reason_code(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets, conflicting_rag=True)
    store = app.state.hitl_store
    owner = Principal('demo-content', 'content')

    store.create_or_get(
        owner, idempotency_key='idem-13-store', reason_code='explicit_user_handoff', route='hitl', metric='dau'
    )
    with pytest.raises((ValueError, HTTPException)) as exc_info:
        store.create_or_get(
            owner, idempotency_key='idem-13-store', reason_code='evidence_conflict', route='hitl', metric='dau'
        )
    _assert_is_conflict_exc(exc_info.value)

    with TestClient(app) as client:
        ok_resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-13-api'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert ok_resp.status_code == 200
        conflict_resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-13-api'},
            json={'question': '日活的口径是什么'},
        )
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()['error_code'] == 'IDEMPOTENCY_CONFLICT'


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_14_idempotent_conflict_different_route(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets, conflicting_rag=True)
    store = app.state.hitl_store
    owner = Principal('demo-content', 'content')

    store.create_or_get(
        owner, idempotency_key='idem-14-store', reason_code='evidence_conflict', route='hitl', metric='dau'
    )
    with pytest.raises((ValueError, HTTPException)) as exc_info:
        store.create_or_get(
            owner, idempotency_key='idem-14-store', reason_code='evidence_conflict', route='rag', metric='dau'
        )
    _assert_is_conflict_exc(exc_info.value)

    with TestClient(app) as client:
        ok_resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-14-api'},
            json={'question': '日活的口径是什么'},
        )
        assert ok_resp.status_code == 200 and ok_resp.json()['reason_code'] == 'evidence_conflict'
        conflict_resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-14-api'},
            json={'question': '查询 2026-01-01 日活数值和口径'},
        )
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()['error_code'] == 'IDEMPOTENCY_CONFLICT'


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_15_idempotent_conflict_different_metric(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    fin = Principal('demo-finance', 'finance')

    store.create_or_get(
        fin, idempotency_key='idem-15-store', reason_code='explicit_user_handoff', route='hitl', metric='gross_pay'
    )
    for other_metric in ('dau', None):
        with pytest.raises((ValueError, HTTPException)) as exc_info:
            store.create_or_get(
                fin, idempotency_key='idem-15-store', reason_code='explicit_user_handoff', route='hitl', metric=other_metric
            )
        _assert_is_conflict_exc(exc_info.value)

    with TestClient(app) as client:
        ok_resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-15-api'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert ok_resp.status_code == 200
        conflict_resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-15-api'},
            json={'question': '请转人工介入'},
        )
        assert conflict_resp.status_code == 409


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_16_idempotent_different_owner_isolated(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    c1, d1 = store.create_or_get(
        Principal('u-a', 'content'), idempotency_key='shared-key-16', reason_code='explicit_user_handoff', route='hitl', metric='dau'
    )
    c2, d2 = store.create_or_get(
        Principal('u-b', 'ads'), idempotency_key='shared-key-16', reason_code='explicit_user_handoff', route='hitl', metric=None
    )
    assert d1 is False and d2 is False
    assert c1['case_id'] != c2['case_id']

    with TestClient(app) as client:
        r1 = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'shared-api-16'},
            json={'question': '请转人工处理 日活异常'},
        ).json()
        r2 = client.post(
            '/ask',
            headers={**_auth_header('ads'), 'Idempotency-Key': 'shared-api-16'},
            json={'question': '请转人工介入'},
        ).json()
        assert r1['deduplicated'] is False and r2['deduplicated'] is False
        assert r1['case_id'] != r2['case_id']


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_17_no_idempotency_key_creates_distinct_cases(backend, tmp_path, shared_offline_assets):
    store, _ = _make_store(backend, tmp_path)
    owner = Principal('demo-content', 'content')
    c1, d1 = store.create_or_get(owner, idempotency_key=None, reason_code='explicit_user_handoff', route='hitl', metric='dau')
    c2, d2 = store.create_or_get(owner, idempotency_key=None, reason_code='explicit_user_handoff', route='hitl', metric='dau')
    assert d1 is False and d2 is False
    assert c1['case_id'] != c2['case_id']


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_18_idempotent_role_downgrade_replay_same_content_forbidden(backend, tmp_path, shared_offline_assets, monkeypatch):
    tok = 'tok-switch-18'
    uid = 'u-switch-18'
    app, _, auth_cfg = _setup_dynamic_auth_app(
        backend, tmp_path, shared_offline_assets, monkeypatch, [(tok, uid, 'finance')]
    )
    store = app.state.hitl_store
    orig, dedup = store.create_or_get(
        Principal(uid, 'finance'),
        idempotency_key='idem-18',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='gross_pay',
    )
    assert dedup is False

    _write_auth_config(auth_cfg, [(tok, uid, 'content')])
    with pytest.raises(PermissionError):
        store.create_or_get(
            Principal(uid, 'content'),
            idempotency_key='idem-18',
            reason_code='explicit_user_handoff',
            route='hitl',
            metric='gross_pay',
        )

    with TestClient(app) as client:
        assert client.get(f"/hitl/{orig['case_id']}", headers=_auth_header(tok, raw_token=True)).status_code == 403
        replay = client.post(
            '/ask',
            headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'idem-18'},
            json={'question': '请转人工处理 gross_pay 异常'},
        )
        assert replay.status_code in (200, 403)
        if replay.status_code == 200:
            assert replay.json()['behavior'] == 'refuse'
        assert orig['case_id'] not in replay.text


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_19_idempotent_role_downgrade_different_authorized_content_forbidden_not_409(
    backend, tmp_path, shared_offline_assets, monkeypatch
):
    tok = 'tok-switch-19'
    uid = 'u-switch-19'
    app, _, auth_cfg = _setup_dynamic_auth_app(
        backend, tmp_path, shared_offline_assets, monkeypatch, [(tok, uid, 'finance')]
    )
    store = app.state.hitl_store
    with TestClient(app) as client:
        orig_resp = client.post(
            '/ask',
            headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'idem-19'},
            json={'question': '请转人工处理 gross_pay 异常'},
        )
        assert orig_resp.status_code == 200
        orig_case_id = orig_resp.json()['case_id']

        _write_auth_config(auth_cfg, [(tok, uid, 'content')])

        for metric_choice in ('dau', None):
            with pytest.raises(PermissionError):
                store.create_or_get(
                    Principal(uid, 'content'),
                    idempotency_key='idem-19',
                    reason_code='explicit_user_handoff',
                    route='hitl',
                    metric=metric_choice,
                )

        for question in ('请转人工处理 日活异常', '请转人工介入'):
            resp = client.post(
                '/ask',
                headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'idem-19'},
                json={'question': question},
            )
            assert resp.status_code == 403
            assert orig_case_id not in resp.text


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_20_idempotent_unauthorized_old_case_no_409_probing_diff(
    backend, tmp_path, shared_offline_assets, monkeypatch
):
    tok = 'tok-switch-20'
    uid = 'u-switch-20'
    app, _, auth_cfg = _setup_dynamic_auth_app(
        backend, tmp_path, shared_offline_assets, monkeypatch, [(tok, uid, 'finance')]
    )
    store = app.state.hitl_store
    orig, _ = store.create_or_get(
        Principal(uid, 'finance'),
        idempotency_key='idem-20',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='gross_pay',
    )

    _write_auth_config(auth_cfg, [(tok, uid, 'content')])
    downgraded = Principal(uid, 'content')
    probe_payloads = [
        ('explicit_user_handoff', 'hitl', None),
        ('explicit_user_handoff', 'hitl', 'dau'),
        ('evidence_conflict', 'rag', 'dau'),
        ('evidence_conflict', 'combined', None),
    ]
    store_msgs = []
    for rc, rt, met in probe_payloads:
        with pytest.raises(PermissionError) as exc_info:
            store.create_or_get(downgraded, idempotency_key='idem-20', reason_code=rc, route=rt, metric=met)
        msg = str(exc_info.value)
        assert 'gross_pay' not in msg
        assert orig['case_id'] not in msg
        store_msgs.append(msg)
    assert len(set(store_msgs)) == 1

    with TestClient(app) as client:
        api_details = []
        for question in ('请转人工介入', '请转人工处理 日活异常'):
            resp = client.post(
                '/ask',
                headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'idem-20'},
                json={'question': question},
            )
            assert resp.status_code == 403
            body = resp.json()
            assert 'gross_pay' not in resp.text
            assert orig['case_id'] not in resp.text
            api_details.append(body.get('detail'))
        assert len(set(api_details)) == 1


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_21_idempotent_corrupted_content_sha256_fail_closed(backend, tmp_path, shared_offline_assets):
    app, pg_pool = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    owner = Principal('demo-content', 'content')
    bad_hashes: list[object] = (
        ['not-sha256', 'abc', b'rawbytes', 'Z' * 64]
        if backend == 'sqlite'
        else ['not-sha256', 'abc', 123, 'Z' * 64]
    )

    with TestClient(app) as client:
        for idx, bad_hash in enumerate(bad_hashes):
            key = f'idem-corrupt-{idx}'
            _inject_case_row(
                backend, store, pg_pool,
                case_id=f'hitl_corrupt_{idx}',
                owner='demo-content',
                role='content',
                idempotency_key=key,
                metric='dau',
                content_sha256=bad_hash,
            )
            with pytest.raises(Exception) as exc_info:
                store.create_or_get(
                    owner, idempotency_key=key, reason_code='explicit_user_handoff', route='hitl', metric='dau'
                )
            assert getattr(exc_info.value, 'status_code', None) != 409
            assert 'Conflict' not in type(exc_info.value).__name__

            resp = client.post(
                '/ask',
                headers={**_auth_header('content'), 'Idempotency-Key': key},
                json={'question': '请转人工处理 日活异常'},
            )
            assert resp.status_code == 503


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_22_public_responses_never_expose_content_sha256(backend, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app(backend, tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    owner = Principal('demo-content', 'content')
    expected_hash = _expected_content_sha256('explicit_user_handoff', 'hitl', 'dau')

    created, dedup = store.create_or_get(
        owner, idempotency_key='idem-22-store', reason_code='explicit_user_handoff', route='hitl', metric='dau'
    )
    assert dedup is False
    _assert_no_content_sha256(created, expected_hash)
    replayed, dedup2 = store.create_or_get(
        owner, idempotency_key='idem-22-store', reason_code='explicit_user_handoff', route='hitl', metric='dau'
    )
    assert dedup2 is True
    _assert_no_content_sha256(replayed, expected_hash)
    fetched = store.get_case(created['case_id'], owner)
    _assert_no_content_sha256(fetched, expected_hash)

    with TestClient(app) as client:
        ask_resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-22-api'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert ask_resp.status_code == 200
        _assert_no_content_sha256(ask_resp.json(), expected_hash)
        get_resp = client.get(f"/hitl/{ask_resp.json()['case_id']}", headers=_auth_header('content'))
        assert get_resp.status_code == 200
        _assert_no_content_sha256(get_resp.json(), expected_hash)


# ===========================================================================
# C. SQLite 迁移 (23–30)
# ===========================================================================

def test_23_sqlite_fresh_init_schema_and_indexes(tmp_path):
    db_path = tmp_path / 'fresh.sqlite'
    HITLStore(db_path)
    con = sqlite3.connect(db_path)
    try:
        cols = {row[1]: row for row in con.execute('PRAGMA table_info(hitl_cases)').fetchall()}
        assert 'content_sha256' in cols
        assert cols['content_sha256'][3] == 0  # notnull == 0 (nullable)

        indexes = con.execute('PRAGMA index_list(hitl_cases)').fetchall()
        index_names = {row[1] for row in indexes}
        assert 'idx_hitl_cases_owner_created' in index_names

        unique_col_sets = []
        for idx in indexes:
            if idx[2] == 1:  # unique
                idx_cols = [c[2] for c in con.execute(f'PRAGMA index_info("{idx[1]}")').fetchall()]
                unique_col_sets.append(tuple(idx_cols))
        assert ('owner', 'idempotency_key') in unique_col_sets
    finally:
        con.close()


def test_24_sqlite_legacy_db_migrates_inplace_preserving_rows(tmp_path):
    db_path = tmp_path / 'legacy.sqlite'
    legacy_rows = [
        {
            'case_id': 'hitl_legacy_1',
            'owner': 'u-legacy-1',
            'role': 'content',
            'idempotency_key': 'k-legacy-1',
            'reason_code': 'explicit_user_handoff',
            'route': 'hitl',
            'metric': 'dau',
        },
        {
            'case_id': 'hitl_legacy_2',
            'owner': 'u-legacy-2',
            'role': 'finance',
            'idempotency_key': 'k-legacy-2',
            'reason_code': 'evidence_conflict',
            'route': 'rag',
            'metric': 'gross_pay',
        },
        {
            'case_id': 'hitl_legacy_3',
            'owner': 'u-legacy-1',
            'role': 'content',
            'idempotency_key': 'k-legacy-3',
            'reason_code': 'explicit_user_handoff',
            'route': 'hitl',
            'metric': None,
        },
    ]
    _create_legacy_sqlite_db(db_path, legacy_rows)

    store = HITLStore(db_path)
    assert store.count_cases() == 3

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        cols = {row['name'] for row in con.execute('PRAGMA table_info(hitl_cases)').fetchall()}
        assert 'content_sha256' in cols
        persisted = {
            r['case_id']: dict(r)
            for r in con.execute('SELECT * FROM hitl_cases ORDER BY case_id').fetchall()
        }
        assert set(persisted) == {'hitl_legacy_1', 'hitl_legacy_2', 'hitl_legacy_3'}
        for orig in legacy_rows:
            got = persisted[orig['case_id']]
            assert got['owner'] == orig['owner']
            assert got['idempotency_key'] == orig['idempotency_key']
            assert got['metric'] == orig['metric']
            assert got['content_sha256'] is None
    finally:
        con.close()


def test_25_sqlite_repeated_init_idempotent(tmp_path):
    db_path = tmp_path / 'repeat_mig.sqlite'
    _create_legacy_sqlite_db(
        db_path,
        [{'case_id': 'hitl_rep_1', 'owner': 'u1', 'idempotency_key': 'k1', 'metric': 'dau'}],
    )
    for _ in range(3):
        store = HITLStore(db_path)
        assert store.count_cases() == 1
    fresh_path = tmp_path / 'repeat_fresh.sqlite'
    for _ in range(3):
        store2 = HITLStore(fresh_path)
        assert store2.count_cases() == 0


def test_26_sqlite_migration_preserves_indexes_and_unique_constraint(tmp_path):
    db_path = tmp_path / 'idx_preserve.sqlite'
    _create_legacy_sqlite_db(
        db_path,
        [{'case_id': 'hitl_idx_1', 'owner': 'u1', 'idempotency_key': 'k1', 'metric': 'dau'}],
    )
    HITLStore(db_path)
    con = sqlite3.connect(db_path)
    try:
        masters = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='hitl_cases'"
            ).fetchall()
        }
        assert 'idx_hitl_cases_owner_created' in masters
        with pytest.raises(sqlite3.IntegrityError):
            with con:
                con.execute(
                    '''
                    INSERT INTO hitl_cases (
                        case_id, owner, role, idempotency_key, status,
                        reason_code, route, metric, created_at, updated_at
                    ) VALUES ('hitl_dup', 'u1', 'content', 'k1', 'pending', 'explicit_user_handoff', 'hitl', 'dau', 1.0, 1.0)
                    '''
                )
    finally:
        con.close()


def test_27_sqlite_legacy_null_hash_authorized_same_content_replay(tmp_path, shared_offline_assets):
    app, _ = _make_backend_app('sqlite', tmp_path, shared_offline_assets)
    del app.state.hitl_store
    db_path = tmp_path / 'app_sqlite' / 'service.sqlite'
    _create_legacy_sqlite_db(
        db_path,
        [
            {
                'case_id': 'hitl_legacy_replay_27',
                'owner': 'demo-content',
                'role': 'content',
                'idempotency_key': 'k-legacy-27',
                'reason_code': 'explicit_user_handoff',
                'route': 'hitl',
                'metric': 'dau',
            }
        ],
    )
    # Re-open via create_app to trigger migration on existing legacy table.
    app = create_app(
        root=tmp_path / 'app_sqlite',
        storage='local',
        routing_enabled=True,
        knowledge_retriever=shared_offline_assets['service'].retrieve,
        workflow_registry=default_registry(),
    )
    store = app.state.hitl_store
    replayed, dedup = store.create_or_get(
        Principal('demo-content', 'content'),
        idempotency_key='k-legacy-27',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='dau',
    )
    assert dedup is True
    assert replayed['case_id'] == 'hitl_legacy_replay_27'

    with TestClient(app) as client:
        resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'k-legacy-27'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert resp.status_code == 200
        assert resp.json()['case_id'] == 'hitl_legacy_replay_27'
        assert resp.json()['deduplicated'] is True

    con = sqlite3.connect(db_path)
    try:
        sha_in_db = con.execute(
            'SELECT content_sha256 FROM hitl_cases WHERE case_id = ?',
            ('hitl_legacy_replay_27',),
        ).fetchone()[0]
        assert sha_in_db is None
    finally:
        con.close()


def test_28_sqlite_legacy_null_hash_different_content_conflict(tmp_path, shared_offline_assets):
    app, _ = _make_backend_app('sqlite', tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    db_path = tmp_path / 'app_sqlite' / 'service.sqlite'
    _inject_case_row(
        'sqlite', store, None,
        case_id='hitl_legacy_diff_28',
        owner='demo-content',
        role='content',
        idempotency_key='k-legacy-28',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='dau',
        content_sha256=None,
    )

    with pytest.raises((ValueError, HTTPException)) as exc_info:
        store.create_or_get(
            Principal('demo-content', 'content'),
            idempotency_key='k-legacy-28',
            reason_code='explicit_user_handoff',
            route='hitl',
            metric=None,
        )
    _assert_is_conflict_exc(exc_info.value)

    with TestClient(app) as client:
        resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'k-legacy-28'},
            json={'question': '请转人工介入'},
        )
        assert resp.status_code == 409

    con = sqlite3.connect(db_path)
    try:
        sha_in_db = con.execute(
            'SELECT content_sha256 FROM hitl_cases WHERE case_id = ?',
            ('hitl_legacy_diff_28',),
        ).fetchone()[0]
        assert sha_in_db is None
    finally:
        con.close()


@pytest.mark.parametrize(
    'bad_fields',
    [
        {'reason_code': ''},
        {'reason_code': 'bad_reason'},
        {'route': ''},
        {'route': 'bad_route'},
        {'status': ''},
        {'status': 'closed'},
        {'metric': b'\x80bad'},
        {'metric': 'unknown_metric_legacy'},
        {'metric': ''},
    ],
)
def test_29_sqlite_legacy_null_hash_corrupted_fields_fail_closed(bad_fields, tmp_path, shared_offline_assets):
    app, _ = _make_backend_app('sqlite', tmp_path, shared_offline_assets)
    store = app.state.hitl_store
    key = f'k-legacy-corrupt-{len(bad_fields)}-{hash(tuple(bad_fields.items())) & 0xffff}'
    _inject_case_row(
        'sqlite', store, None,
        case_id=f'hitl_{key}',
        owner='demo-content',
        role='content',
        idempotency_key=key,
        status=bad_fields.get('status', 'pending'),
        reason_code=bad_fields.get('reason_code', 'explicit_user_handoff'),
        route=bad_fields.get('route', 'hitl'),
        metric=bad_fields.get('metric', 'dau'),
        content_sha256=None,
    )
    with pytest.raises(Exception) as exc_info:
        store.create_or_get(
            Principal('demo-content', 'content'),
            idempotency_key=key,
            reason_code='explicit_user_handoff',
            route='hitl',
            metric='dau',
        )
    assert getattr(exc_info.value, 'status_code', None) != 409

    with TestClient(app) as client:
        resp = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': key},
            json={'question': '请转人工处理 日活异常'},
        )
        assert resp.status_code in (403, 503)


def test_30_sqlite_legacy_null_hash_role_downgrade_forbidden(tmp_path, shared_offline_assets, monkeypatch):
    tok = 'tok-switch-30'
    uid = 'u-switch-30'
    app, _, auth_cfg = _setup_dynamic_auth_app(
        'sqlite', tmp_path, shared_offline_assets, monkeypatch, [(tok, uid, 'content')]
    )
    store = app.state.hitl_store
    _inject_case_row(
        'sqlite', store, None,
        case_id='hitl_legacy_gross_pay_30',
        owner=uid,
        role='finance',
        idempotency_key='k-legacy-30',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='gross_pay',
        content_sha256=None,
    )

    downgraded = Principal(uid, 'content')
    for m in ('gross_pay', 'dau', None):
        with pytest.raises(PermissionError):
            store.create_or_get(
                downgraded,
                idempotency_key='k-legacy-30',
                reason_code='explicit_user_handoff',
                route='hitl',
                metric=m,
            )

    with TestClient(app) as client:
        assert client.get('/hitl/hitl_legacy_gross_pay_30', headers=_auth_header(tok, raw_token=True)).status_code == 403
        for q in ('请转人工处理 日活异常', '请转人工介入'):
            resp = client.post(
                '/ask',
                headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'k-legacy-30'},
                json={'question': q},
            )
            assert resp.status_code == 403


# ===========================================================================
# D. 并发与双后端一致性 (31–38)
# ===========================================================================

def test_31_sqlite_concurrent_same_content_threads(tmp_path):
    store = HITLStore(tmp_path / 'conc_same.sqlite')
    owner = Principal('u-conc-31', 'content')
    barrier = threading.Barrier(8)

    def worker(_i: int):
        barrier.wait(timeout=5)
        return store.create_or_get(
            owner,
            idempotency_key='idem-conc-31',
            reason_code='explicit_user_handoff',
            route='hitl',
            metric='dau',
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    case_ids = {rec['case_id'] for rec, _ in results}
    dedup_flags = [dedup for _, dedup in results]
    assert len(case_ids) == 1
    assert dedup_flags.count(False) == 1
    assert dedup_flags.count(True) == 7
    assert store.count_cases() == 1


def test_32_sqlite_concurrent_different_content_threads(tmp_path):
    store = HITLStore(tmp_path / 'conc_diff.sqlite')
    owner = Principal('u-conc-32', 'content')
    payloads = [
        ('explicit_user_handoff', 'hitl', 'dau'),
        ('evidence_conflict', 'rag', 'dau'),
        ('explicit_user_handoff', 'hitl', None),
        ('evidence_conflict', 'combined', 'dau'),
    ]
    barrier = threading.Barrier(len(payloads))

    def worker(args):
        rc, rt, met = args
        barrier.wait(timeout=5)
        try:
            rec, dedup = store.create_or_get(
                owner, idempotency_key='idem-conc-32', reason_code=rc, route=rt, metric=met
            )
            return ('ok', rec, dedup)
        except Exception as exc:
            return ('err', exc)

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        outcomes = list(pool.map(worker, payloads))

    successes = [o for o in outcomes if o[0] == 'ok']
    errors = [o for o in outcomes if o[0] == 'err']
    assert len(successes) == 1
    assert successes[0][2] is False
    assert len(errors) == len(payloads) - 1
    for _, exc in errors:
        _assert_is_conflict_exc(exc)
    assert store.count_cases() == 1


def test_33_sqlite_multi_connection_race(tmp_path):
    db_path = tmp_path / 'multi_conn.sqlite'
    HITLStore(db_path)
    owner = Principal('u-conc-33', 'content')
    barrier = threading.Barrier(6)

    def worker(_i: int):
        local_store = HITLStore(db_path)
        barrier.wait(timeout=5)
        return local_store.create_or_get(
            owner,
            idempotency_key='idem-multi-conn-33',
            reason_code='explicit_user_handoff',
            route='hitl',
            metric='dau',
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, range(6)))

    case_ids = {rec['case_id'] for rec, _ in results}
    dedups = [d for _, d in results]
    assert len(case_ids) == 1
    assert dedups.count(False) == 1
    assert dedups.count(True) == 5
    assert HITLStore(db_path).count_cases() == 1


def test_34_parity_content_sha256_sqlite_vs_pg(tmp_path):
    sq_store, _ = _make_store('sqlite', tmp_path / 'sq')
    pg_store, pg_pool = _make_store('pg_mock', tmp_path / 'pg')
    fin = Principal('u-parity-34', 'finance')
    combos = [
        ('explicit_user_handoff', 'hitl', None),
        ('explicit_user_handoff', 'hitl', 'dau'),
        ('evidence_conflict', 'rag', 'dau'),
        ('evidence_conflict', 'combined', 'gross_pay'),
    ]
    for idx, (rc, rt, met) in enumerate(combos):
        key = f'idem-34-{idx}'
        sq_case, _ = sq_store.create_or_get(fin, idempotency_key=key, reason_code=rc, route=rt, metric=met)
        pg_case, _ = pg_store.create_or_get(fin, idempotency_key=key, reason_code=rc, route=rt, metric=met)
        expected_hash = _expected_content_sha256(rc, rt, met)
        assert _SHA256_RE.fullmatch(expected_hash)

        con = sqlite3.connect(sq_store.db_path)
        try:
            sq_hash = con.execute(
                'SELECT content_sha256 FROM hitl_cases WHERE case_id = ?',
                (sq_case['case_id'],),
            ).fetchone()[0]
        finally:
            con.close()
        pg_hash = pg_pool.hitl_cases[pg_case['case_id']]['content_sha256']
        assert sq_hash == expected_hash
        assert pg_hash == expected_hash


def test_35_parity_authorization_sqlite_vs_pg(tmp_path):
    sq_store, _ = _make_store('sqlite', tmp_path / 'sq')
    pg_store, pg_pool = _make_store('pg_mock', tmp_path / 'pg')

    for backend, store, pool in [('sqlite', sq_store, None), ('pg_mock', pg_store, pg_pool)]:
        c_dau, _ = store.create_or_get(
            Principal('u-owner', 'finance'), idempotency_key='k-dau', reason_code='explicit_user_handoff', route='hitl', metric='dau'
        )
        c_gp, _ = store.create_or_get(
            Principal('u-owner', 'finance'), idempotency_key='k-gp', reason_code='explicit_user_handoff', route='hitl', metric='gross_pay'
        )
        c_none, _ = store.create_or_get(
            Principal('u-owner', 'finance'), idempotency_key='k-none', reason_code='explicit_user_handoff', route='hitl', metric=None
        )
        c_unk = _inject_case_row(
            backend, store, pool, case_id=f'unk_{backend}', owner='u-owner', role='admin', metric='unknown_xyz'
        )
        c_empty = _inject_case_row(
            backend, store, pool, case_id=f'empty_{backend}', owner='u-owner', role='admin', metric=''
        )
        c_ws = _inject_case_row(
            backend, store, pool, case_id=f'ws_{backend}', owner='u-owner', role='admin', metric='   '
        )
        c_badtype = _inject_case_row(
            backend, store, pool,
            case_id=f'badtype_{backend}',
            owner='u-owner',
            role='admin',
            metric=b'\x00\x01' if backend == 'sqlite' else ['dau'],
        )

        assert store.get_case(c_dau['case_id'], Principal('u-owner', 'finance'))['metric'] == 'dau'
        assert store.get_case(c_none['case_id'], Principal('u-owner', 'content'))['metric'] is None
        for other in (Principal('u-other', 'content'), Principal('u-admin', 'admin')):
            with pytest.raises(PermissionError):
                store.get_case(c_dau['case_id'], other)
        with pytest.raises(PermissionError):
            store.get_case(c_gp['case_id'], Principal('u-owner', 'content'))
        for bad_id in (c_unk, c_empty, c_ws):
            with pytest.raises(PermissionError):
                store.get_case(bad_id, Principal('u-owner', 'admin'))
        with pytest.raises((PermissionError, ValueError, TypeError)):
            store.get_case(c_badtype, Principal('u-owner', 'admin'))


def test_36_parity_idempotency_conflict_sqlite_vs_pg(tmp_path):
    sq_store, _ = _make_store('sqlite', tmp_path / 'sq')
    pg_store, _ = _make_store('pg_mock', tmp_path / 'pg')

    for store in (sq_store, pg_store):
        fin = Principal('u-36', 'finance')
        store.create_or_get(fin, idempotency_key='k-36', reason_code='explicit_user_handoff', route='hitl', metric='gross_pay')
        for kwargs in [
            {'reason_code': 'evidence_conflict', 'route': 'hitl', 'metric': 'gross_pay'},
            {'reason_code': 'explicit_user_handoff', 'route': 'rag', 'metric': 'gross_pay'},
            {'reason_code': 'explicit_user_handoff', 'route': 'hitl', 'metric': 'dau'},
        ]:
            with pytest.raises((ValueError, HTTPException)) as exc_info:
                store.create_or_get(fin, idempotency_key='k-36', **kwargs)
            _assert_is_conflict_exc(exc_info.value)

        downgraded = Principal('u-36', 'content')
        for met in ('dau', None):
            with pytest.raises(PermissionError):
                store.create_or_get(
                    downgraded, idempotency_key='k-36', reason_code='explicit_user_handoff', route='hitl', metric=met
                )


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_37_api_vs_storage_status_contract_parity(backend, tmp_path, shared_offline_assets, monkeypatch):
    tok_fin = 'tok-37-fin'
    tok_other = 'tok-37-other'
    uid = 'u-37'
    app, pg_pool, auth_cfg = _setup_dynamic_auth_app(
        backend,
        tmp_path,
        shared_offline_assets,
        monkeypatch,
        [(tok_fin, uid, 'finance'), (tok_other, 'u-other-37', 'admin')],
    )
    store = app.state.hitl_store
    with TestClient(app) as client:
        # 200 create + read
        r_ok = client.post(
            '/ask',
            headers={**_auth_header(tok_fin, raw_token=True), 'Idempotency-Key': 'k-37-ok'},
            json={'question': '请转人工处理 gross_pay 异常'},
        )
        assert r_ok.status_code == 200
        cid = r_ok.json()['case_id']
        assert client.get(f'/hitl/{cid}', headers=_auth_header(tok_fin, raw_token=True)).status_code == 200

        # 409 conflict
        r_409 = client.post(
            '/ask',
            headers={**_auth_header(tok_fin, raw_token=True), 'Idempotency-Key': 'k-37-ok'},
            json={'question': '请转人工介入'},
        )
        assert r_409.status_code == 409

        # 404 nonexistent
        assert client.get('/hitl/hitl_missing_37', headers=_auth_header(tok_fin, raw_token=True)).status_code == 404

        # 403 cross-owner admin & downgraded replay
        assert client.get(f'/hitl/{cid}', headers=_auth_header(tok_other, raw_token=True)).status_code == 403
        _write_auth_config(auth_cfg, [(tok_fin, uid, 'content'), (tok_other, 'u-other-37', 'admin')])
        assert client.get(f'/hitl/{cid}', headers=_auth_header(tok_fin, raw_token=True)).status_code == 403
        assert (
            client.post(
                '/ask',
                headers={**_auth_header(tok_fin, raw_token=True), 'Idempotency-Key': 'k-37-ok'},
                json={'question': '请转人工介入'},
            ).status_code
            == 403
        )

        # 503 corrupted hash
        _inject_case_row(
            backend, store, pg_pool,
            case_id='hitl_37_corrupt',
            owner=uid,
            role='content',
            idempotency_key='k-37-corrupt',
            metric='dau',
            content_sha256='bad-hash',
        )
        r_503 = client.post(
            '/ask',
            headers={**_auth_header(tok_fin, raw_token=True), 'Idempotency-Key': 'k-37-corrupt'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert r_503.status_code == 503


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_38_error_responses_zero_sensitive_leakage(backend, tmp_path, shared_offline_assets, monkeypatch):
    tok_main = 'tok-38-main'
    tok_other = 'tok-38-other'
    uid_main = 'u-38-main'
    uid_other = 'u-secret-other-user'
    app, pg_pool, auth_cfg = _setup_dynamic_auth_app(
        backend,
        tmp_path,
        shared_offline_assets,
        monkeypatch,
        [(tok_main, uid_main, 'finance'), (tok_other, uid_other, 'finance')],
    )
    store = app.state.hitl_store
    known_hash = _expected_content_sha256('explicit_user_handoff', 'hitl', 'gross_pay')
    with TestClient(app) as client:
        cid_main = client.post(
            '/ask',
            headers={**_auth_header(tok_main, raw_token=True), 'Idempotency-Key': 'k-38-main'},
            json={'question': '请转人工处理 gross_pay 异常'},
        ).json()['case_id']
        cid_other = client.post(
            '/ask',
            headers={**_auth_header(tok_other, raw_token=True), 'Idempotency-Key': 'k-38-other'},
            json={'question': '请转人工处理 arppu 异常'},
        ).json()['case_id']

        error_responses = []

        # 409 conflict
        error_responses.append(
            client.post(
                '/ask',
                headers={**_auth_header(tok_main, raw_token=True), 'Idempotency-Key': 'k-38-main'},
                json={'question': '请转人工介入'},
            )
        )
        # 403 cross-owner
        error_responses.append(client.get(f'/hitl/{cid_other}', headers=_auth_header(tok_main, raw_token=True)))

        # 403 after downgrade
        _write_auth_config(auth_cfg, [(tok_main, uid_main, 'content'), (tok_other, uid_other, 'finance')])
        error_responses.append(client.get(f'/hitl/{cid_main}', headers=_auth_header(tok_main, raw_token=True)))
        error_responses.append(
            client.post(
                '/ask',
                headers={**_auth_header(tok_main, raw_token=True), 'Idempotency-Key': 'k-38-main'},
                json={'question': '请转人工介入'},
            )
        )

        # 503 storage failure with SQL/exception marker
        if backend == 'sqlite':
            def fail_connect(*args, **kwargs):
                raise sqlite3.OperationalError('OperationalError: SELECT * FROM app_state.hitl_cases arppu')

            monkeypatch.setattr(store, '_connect', fail_connect)
        else:
            assert pg_pool is not None
            pg_pool.fail_hitl_read_exc = RuntimeError('OperationalError: SELECT * FROM app_state.hitl_cases gross_pay')

        error_responses.append(client.get(f'/hitl/{cid_main}', headers=_auth_header(tok_main, raw_token=True)))

        forbidden_substrings = [
            'SELECT',
            'INSERT',
            'app_state',
            'hitl_cases',
            'OperationalError',
            'IntegrityError',
            'Traceback',
            known_hash,
            uid_other,
            'gross_pay',
            'arppu',
        ]
        assert [r.status_code for r in error_responses] == [409, 403, 403, 403, 503]
        for resp in error_responses:
            text = resp.text
            for marker in forbidden_substrings:
                assert marker not in text, f'Leaked {marker!r} in status={resp.status_code}: {text}'



# ===========================================================================
# E. 复核补充：stored_hash 与实际工单字段不一致的完整性检查 (39)
# ===========================================================================


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_39_idempotent_stored_hash_mismatch_with_row_content_fail_closed(
    backend, tmp_path, shared_offline_assets, monkeypatch
):
    """Valid 64-hex stored_hash disagreeing with existing row fields MUST fail closed (503/403), never 200 or 409."""
    from agent.hitl import HITLRecordCorruptedError

    tok = 'tok-39-user'
    uid = 'user-39'
    app, pg_pool, auth_cfg = _setup_dynamic_auth_app(
        backend, tmp_path, shared_offline_assets, monkeypatch, [(tok, uid, 'finance')]
    )
    store = app.state.hitl_store
    principal_fin = Principal(uid, 'finance')
    principal_downgraded = Principal(uid, 'content')

    # Helper to read raw persisted hash without modifying it.
    def _read_stored_hash(case_id: str) -> str | None:
        if backend == 'sqlite':
            with sqlite3.connect(store.db_path) as con:
                row = con.execute('SELECT content_sha256 FROM hitl_cases WHERE case_id = ?', (case_id,)).fetchone()
            assert row is not None
            return row[0]
        assert pg_pool is not None
        return pg_pool.hitl_cases[case_id]['content_sha256']

    # Case A: valid 64-char hex stored_hash disagrees with row's (explicit_user_handoff, hitl, dau)
    mismatch_hex = 'a' * 64
    _inject_case_row(
        backend, store, pg_pool,
        case_id='hitl_39_a',
        owner=uid,
        role='finance',
        idempotency_key='idem-39-a',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='dau',
        content_sha256=mismatch_hex,
    )

    # Case B: tampered stored_hash equals incoming expected_hash of DIFFERENT content (metric=None)
    # while row itself is (explicit_user_handoff, hitl, metric='dau')!
    incoming_none_hash = _expected_content_sha256('explicit_user_handoff', 'hitl', None)
    _inject_case_row(
        backend, store, pg_pool,
        case_id='hitl_39_b',
        owner=uid,
        role='finance',
        idempotency_key='idem-39-b',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='dau',
        content_sha256=incoming_none_hash,
    )

    # Case C: downgraded role accessing tampered row (gross_pay, stored_hash equals incoming dau hash)
    # MUST raise PermissionError / 403 FIRST (auth before hash integrity!).
    incoming_dau_hash = _expected_content_sha256('explicit_user_handoff', 'hitl', 'dau')
    _inject_case_row(
        backend, store, pg_pool,
        case_id='hitl_39_c',
        owner=uid,
        role='finance',
        idempotency_key='idem-39-c',
        reason_code='explicit_user_handoff',
        route='hitl',
        metric='gross_pay',
        content_sha256=incoming_dau_hash,
    )

    with TestClient(app) as client:
        # Scenario A: store + API fail closed with 503, never 409/200, stored_hash unmutated
        with pytest.raises(HITLRecordCorruptedError):
            store.create_or_get(
                principal_fin,
                idempotency_key='idem-39-a',
                reason_code='explicit_user_handoff',
                route='hitl',
                metric='dau',
            )
        resp_a = client.post(
            '/ask',
            headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'idem-39-a'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert resp_a.status_code == 503, (backend, resp_a.status_code, resp_a.text)
        assert _read_stored_hash('hitl_39_a') == mismatch_hex

        # Scenario B: store + API MUST NOT return deduplicated=True / 200! Must fail closed 503.
        with pytest.raises(HITLRecordCorruptedError):
            store.create_or_get(
                principal_fin,
                idempotency_key='idem-39-b',
                reason_code='explicit_user_handoff',
                route='hitl',
                metric=None,
            )
        resp_b = client.post(
            '/ask',
            headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'idem-39-b'},
            json={'question': '请转人工介入'},
        )
        assert resp_b.status_code == 503, (backend, resp_b.status_code, resp_b.text)
        assert _read_stored_hash('hitl_39_b') == incoming_none_hash

        # Scenario C: role downgrade -> PermissionError / 403 BEFORE integrity check (503) or conflict (409)
        _write_auth_config(auth_cfg, [(tok, uid, 'content')])
        with pytest.raises(PermissionError):
            store.create_or_get(
                principal_downgraded,
                idempotency_key='idem-39-c',
                reason_code='explicit_user_handoff',
                route='hitl',
                metric='dau',
            )
        resp_c = client.post(
            '/ask',
            headers={**_auth_header(tok, raw_token=True), 'Idempotency-Key': 'idem-39-c'},
            json={'question': '请转人工处理 日活异常'},
        )
        assert resp_c.status_code == 403, (backend, resp_c.status_code, resp_c.text)
        assert _read_stored_hash('hitl_39_c') == incoming_dau_hash
