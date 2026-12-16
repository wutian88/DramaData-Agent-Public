"""Offline E2-2A trace authorization test suite covering all 22 scenarios across SQLite, PG mock, and archive."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import socket
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

import agent.api as api_mod
import agent.question_service as question_service_mod
from agent.api import create_app
from agent.application_state import PgApplicationState
import agent.auth as auth_mod
from agent.auth import Principal, policy_version
from warehouse.engine import Warehouse


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().casefold()
    return normalized in {'127.0.0.1', '::1', 'localhost'} or normalized.startswith('127.')


@pytest.fixture(autouse=True)
def offline_env_and_network_guard(monkeypatch):
    """Enforce strictly offline env flags and block outbound non-loopback sockets."""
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

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection

    def _guard_addr(sock, address):
        unix_family = getattr(socket, 'AF_UNIX', None)
        if unix_family is not None and sock.family == unix_family:
            return
        if isinstance(address, tuple) and address and _is_loopback_host(address[0]):
            return
        raise RuntimeError(f'Outbound network blocked in offline test: {address!r}')

    def guarded_connect(self, address):
        _guard_addr(self, address)
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        _guard_addr(self, address)
        return orig_connect_ex(self, address)

    def guarded_create_connection(address, *args, **kwargs):
        if not (isinstance(address, tuple) and address and _is_loopback_host(address[0])):
            raise RuntimeError(f'Outbound network blocked in offline test: {address!r}')
        return orig_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, 'connect', guarded_connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', guarded_connect_ex)
    monkeypatch.setattr(socket, 'create_connection', guarded_create_connection)


class _DummyRetriever:
    """Minimal offline retriever stub so routing=True tests avoid external/index work."""

    def retrieve(self, _question, _principal, **_kwargs):
        return []


class _PublishedWarehouse:
    """Lightweight published warehouse stub matching Warehouse status/batch contract."""

    storage = 'local'

    def current_batch(self):
        return 'good-one'

    def status(self):
        return {'batch_id': 'good-one', 'data_as_of': '2026-01-14'}


class _FakePgState:
    """In-memory duck-typed PgApplicationState for offline PG authorization & fault tests."""

    def __init__(self, *, fail_get_trace=False, fail_finish=False, fail_finish_exc=None):
        self.fail_get_trace = fail_get_trace
        self.fail_finish = fail_finish
        self.fail_finish_exc = fail_finish_exc
        self.sessions = {}
        self.requests = {}
        self.traces = {}
        self.cases = {}
        self.finish_calls = []
        self.get_trace_calls = []

    def close(self):
        return None

    def get_session(self, session_id):
        return self.sessions.get(session_id)

    def begin(self, request_id, session_id, owner, now):
        self.sessions.setdefault(session_id, {'owner': owner, 'plan': {}, 'updated': now})
        self.requests[request_id] = {'session_id': session_id, 'owner': owner, 'status': 'running'}

    def finish(self, request_id, session_id, owner, payload, *, status, plan=None):
        self.finish_calls.append({
            'request_id': request_id,
            'session_id': session_id,
            'owner': owner,
            'payload': payload,
            'status': status,
            'plan': plan,
        })
        if self.fail_finish:
            raise (self.fail_finish_exc or RuntimeError('request no longer owns running state'))
        self.requests[request_id]['status'] = status
        self.traces[request_id] = {
            'owner': owner,
            'payload': {'policy_version': policy_version(), 'result': payload},
        }
        if plan is not None:
            self.sessions[session_id]['plan'] = plan

    def get_trace(self, trace_id):
        self.get_trace_calls.append(trace_id)
        if self.fail_get_trace:
            raise RuntimeError('pg get_trace unavailable')
        return self.traces.get(trace_id)

    def create_or_get(self, principal, *, idempotency_key=None, reason_code, route, metric=None):
        cid = 'hitl_' + (idempotency_key or 'auto')
        rec = {
            'case_id': cid,
            'status': 'pending',
            'reason_code': reason_code,
            'route': route,
            'metric': metric,
            'owner': principal.user_id,
        }
        self.cases[cid] = rec
        return rec, False

    def get_case(self, case_id, principal):
        rec = self.cases.get(case_id)
        if rec and rec['owner'] != principal.user_id:
            raise PermissionError('forbidden')
        return rec


def _auth_header(token_or_role: str) -> dict[str, str]:
    token = token_or_role if token_or_role.startswith('tok-') else f'demo-{token_or_role}'
    return {'Authorization': f'Bearer {token}'}


def _envelope(result: dict, pv: str | None = None) -> dict:
    return {'policy_version': policy_version() if pv is None else pv, 'result': result}


def _answer_result(
    metric: str | None = 'dau',
    *,
    sql: str | None = 'SELECT 123 AS value',
    rows: list | None = None,
    plan: dict | None = None,
    definitions: dict | None = None,
    conflict_metrics: list | None = None,
    partial: bool | None = None,
    citations: list | None = None,
    answer: str = '查询结果为 123。',
    definition: str = '日活跃用户数',
) -> dict:
    payload = {
        'behavior': 'answer',
        'route': 'workflow',
        'answer': answer,
        'rows': [{'value': 123}] if rows is None else rows,
        'sql': sql,
        'metric': metric,
        'definition': definition,
        'data_as_of': '2026-01-14',
        'trace': [{'step': 'complete', 'route': 'workflow'}],
        'plan': {'metric': metric} if (plan is None and metric is not None) else ({} if plan is None else plan),
        'mode': 'mock',
        'citations': [] if citations is None else citations,
    }
    if definitions is not None:
        payload['definitions'] = definitions
    if conflict_metrics is not None:
        payload['conflict_metrics'] = conflict_metrics
    if partial is not None:
        payload['partial'] = partial
    return payload


def _metricless_result(behavior: str, *, extra: dict | None = None) -> dict:
    if behavior == 'hitl':
        payload = {
            'behavior': 'hitl',
            'route': 'hitl',
            'status': 'pending',
            'case_status': 'pending',
            'case_id': 'hitl_case_001',
            'reason_code': 'explicit_user_handoff',
            'deduplicated': False,
            'answer': '已转人工处理，工单编号：hitl_case_001，当前状态：pending。',
            'rows': [],
            'sql': None,
            'metric': None,
            'definition': '',
            'data_as_of': '2026-01-14',
            'trace': [
                {'step': 'hitl_case', 'case_id': 'hitl_case_001', 'status': 'pending', 'reason_code': 'explicit_user_handoff'},
                {'step': 'complete', 'route': 'hitl'},
            ],
            'plan': {},
            'mode': 'mock',
            'citations': [],
        }
    elif behavior == 'clarify':
        payload = {
            'behavior': 'clarify',
            'route': 'clarify',
            'answer': '请明确要查询的指标和日期范围（例如：2026-01-01 日活）。',
            'rows': [],
            'sql': None,
            'metric': None,
            'definition': '',
            'data_as_of': '2026-01-14',
            'trace': [{'step': 'complete', 'route': 'clarify'}],
            'plan': {},
            'mode': 'mock',
            'citations': [],
        }
    elif behavior == 'refuse':
        payload = {
            'behavior': 'refuse',
            'route': 'refuse',
            'behavior_source': 'system_validation',
            'error_category': 'metric_not_authorized',
            'answer': '当前身份无权查询该范围，请联系管理员。',
            'rows': [],
            'sql': None,
            'metric': None,
            'definition': '',
            'data_as_of': '2026-01-14',
            'trace': [{'step': 'pre_routing_rbac', 'accepted': False}, {'step': 'complete', 'route': 'refuse'}],
            'plan': {},
            'mode': 'mock',
            'citations': [],
        }
    else:
        payload = {
            'behavior': behavior,
            'route': behavior,
            'answer': '处理状态说明。',
            'rows': [],
            'sql': None,
            'metric': None,
            'definition': '',
            'data_as_of': '2026-01-14',
            'trace': [{'step': 'complete', 'route': behavior}],
            'plan': {},
            'mode': 'mock',
            'citations': [],
        }
    if extra:
        payload.update(extra)
    return payload


def _seed_sqlite_trace(root: Path, trace_id: str, owner: str, raw_payload: object, created: float = 100.0) -> None:
    db_path = root / 'service.sqlite'
    serialized = raw_payload if isinstance(raw_payload, str) else json.dumps(raw_payload, ensure_ascii=False)
    with sqlite3.connect(db_path) as con:
        con.executescript(
            '''
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, owner TEXT NOT NULL,
              plan TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS traces(id TEXT PRIMARY KEY, owner TEXT NOT NULL,
              payload TEXT NOT NULL, created REAL NOT NULL);
            '''
        )
        con.execute('INSERT OR REPLACE INTO traces VALUES (?,?,?,?)', (trace_id, owner, serialized, created))


def _make_backend_client(
    tmp_path: Path,
    monkeypatch,
    backend: str,
    *,
    trace_id: str | None = None,
    owner: str | None = None,
    stored_payload: object = None,
    raw_sqlite_only: bool = False,
) -> tuple[TestClient, _FakePgState | None]:
    """Create a TestClient for one of the 4 trace-read backends, optionally seeding a trace."""
    pg_state: _FakePgState | None = None
    if backend == 'sqlite_active':
        monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '0')
        if trace_id is not None:
            _seed_sqlite_trace(tmp_path, trace_id, owner, stored_payload)
    elif backend == 'pg_active':
        monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '0')
        pg_state = _FakePgState()
        if trace_id is not None and not raw_sqlite_only:
            pg_state.traces[trace_id] = {'owner': owner, 'payload': stored_payload}
    elif backend == 'sqlite_archive_rollback':
        monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '1')
        if trace_id is not None:
            _seed_sqlite_trace(tmp_path, trace_id, owner, stored_payload)
    elif backend == 'pg_miss_archive_fallback':
        monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '0')
        pg_state = _FakePgState()
        if trace_id is not None:
            _seed_sqlite_trace(tmp_path, trace_id, owner, stored_payload)
    else:
        raise ValueError(f'Unknown backend: {backend}')

    app = create_app(
        root=tmp_path,
        warehouse=_PublishedWarehouse(),
        routing_enabled=True,
        knowledge_retriever=_DummyRetriever(),
        application_state=pg_state,
    )
    return TestClient(app), pg_state


def _write_auth_config(path: Path, entries: list[tuple[str, str, str]]) -> None:
    payload = {
        'credentials': [
            {'sha256': hashlib.sha256(token.encode()).hexdigest(), 'user_id': user_id, 'role': role}
            for token, user_id, role in entries
        ]
    }
    path.write_text(json.dumps(payload), encoding='utf-8')


def _assert_no_secrets(text: str, markers: tuple[str, ...]) -> None:
    sanitized = text
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and 'request_id' in parsed:
        # Exclude random hex request_id UUID so numeric row sentinels (e.g. '77') cannot collide.
        scrubbed = {k: v for k, v in parsed.items() if k != 'request_id'}
        sanitized = json.dumps(scrubbed, ensure_ascii=False)
    for marker in markers:
        assert marker not in sanitized, f'Unauthorized marker {marker!r} leaked in response: {text}'


ALL_FOUR_BACKENDS = ('sqlite_active', 'pg_active', 'sqlite_archive_rollback', 'pg_miss_archive_fallback')
THREE_CORE_BACKENDS = ('sqlite_active', 'pg_active', 'sqlite_archive_rollback')


# ---------------------------------------------------------------------------
# 01 - 08: Single-metric, Cross-owner, Admin (P1), Role downgrade, Policy drift
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_01_owner_authorized_single_metric_answer(tmp_path, monkeypatch, backend):
    result = _answer_result('dau', sql='SELECT COUNT(DISTINCT user_id) FROM dwd_activity', rows=[{'value': 321}])
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-01', owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get('/trace/trace-01', headers=_auth_header('content'))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    if backend in ('sqlite_active', 'pg_active'):
        assert body['behavior'] == 'answer'
        assert body['metric'] == 'dau'
        assert body['rows'] == [{'value': 321}]
        assert 'SELECT COUNT' in body['sql']
    else:
        assert body == {
            'trace_id': 'trace-01',
            'source': 'sqlite_archive',
            'created': 100.0,
            'metrics': ['dau'],
            'behavior': 'answer',
        }
        assert 'sql' not in body and 'rows' not in body and 'answer' not in body


@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_02_cross_owner_non_admin_forbidden(tmp_path, monkeypatch, backend):
    result = _answer_result('dau', sql='SELECT SECRET_OWNER_SQL', answer='SECRET_OWNER_ANSWER')
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-02', owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        # demo-finance has dau permission, demo-ads does not; both are non-admin cross-owner.
        for caller in ('finance', 'ads'):
            resp = client.get('/trace/trace-02', headers=_auth_header(caller))
            assert resp.status_code == 403, (backend, caller, resp.text)
            _assert_no_secrets(resp.text, ('SECRET_OWNER_SQL', 'SECRET_OWNER_ANSWER', 'dau'))


@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_03_admin_cross_owner_authorized_metric_active_vs_archive(tmp_path, monkeypatch, backend):
    """P1: admin keeps cross-owner read on active endpoints, but archive MUST deny admin."""
    result = _answer_result('gross_pay', sql='SELECT SUM(amount_cents) FROM dwd_orders', rows=[{'value': 1050.0}])
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-03', owner='demo-finance', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get('/trace/trace-03', headers=_auth_header('admin'))
    if backend in ('sqlite_active', 'pg_active'):
        assert resp.status_code == 200, resp.text
        assert resp.json()['metric'] == 'gross_pay'
    else:
        assert resp.status_code == 403, (backend, resp.text)
        _assert_no_secrets(resp.text, ('dwd_orders', 'gross_pay', '1050'))


@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_04_admin_cross_owner_forbidden_metric_denied(tmp_path, monkeypatch, backend):
    """P1: active admin cross-owner read MUST still enforce current allowed_metric."""
    restricted_policy = {
        role: ({'metrics': frozenset({'dau'}), 'tables': spec['tables']} if role == 'admin' else spec)
        for role, spec in auth_mod.ROLE_POLICY.items()
    }
    monkeypatch.setattr(auth_mod, 'ROLE_POLICY', restricted_policy)

    result = _answer_result('gross_pay', sql='SELECT SUM(amount_cents) FROM dwd_orders', rows=[{'value': 1050.0}])
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-04', owner='demo-finance', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get('/trace/trace-04', headers=_auth_header('admin'))
    assert resp.status_code == 403, (backend, resp.text)
    _assert_no_secrets(resp.text, ('dwd_orders', 'gross_pay', '1050'))


@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_05_owner_role_downgrade_after_write_denied(tmp_path, monkeypatch, backend):
    """Role downgrade (finance -> content) denies owner access to gross_pay while keeping dau."""
    cfg_path = tmp_path / 'auth_config.json'
    _write_auth_config(cfg_path, [('tok-op', 'op-user', 'finance')])
    monkeypatch.setenv('DRAMA_AUTH_CONFIG', str(cfg_path))
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '0')

    gross_res = _answer_result('gross_pay', sql='SELECT SECRET_GROSS_SQL', rows=[{'value': 888}])
    dau_res = _answer_result('dau', sql='SELECT dau FROM dwd_activity', rows=[{'value': 55}])

    client, pg_state = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-05-gross', owner='op-user', stored_payload=_envelope(gross_res),
    )
    if backend == 'pg_active':
        pg_state.traces['trace-05-dau'] = {'owner': 'op-user', 'payload': _envelope(dau_res)}
    else:
        _seed_sqlite_trace(tmp_path, 'trace-05-dau', 'op-user', _envelope(dau_res))

    with client:
        assert client.get('/trace/trace-05-gross', headers=_auth_header('tok-op')).status_code == 200
        # Downgrade role on disk without changing policy_version().
        _write_auth_config(cfg_path, [('tok-op', 'op-user', 'content')])
        resp_gross = client.get('/trace/trace-05-gross', headers=_auth_header('tok-op'))
        resp_dau = client.get('/trace/trace-05-dau', headers=_auth_header('tok-op'))

    assert resp_gross.status_code == 403, (backend, resp_gross.text)
    _assert_no_secrets(resp_gross.text, ('SECRET_GROSS_SQL', 'gross_pay', '888'))
    assert resp_dau.status_code == 200, (backend, resp_dau.text)


@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_06_read_after_policy_version_change_denied(tmp_path, monkeypatch, backend):
    """P3: policy_version mismatch at read time fails closed (403) across SQLite, PG, and archive."""
    result = _answer_result('dau', sql='SELECT SECRET_POLICY_SQL', rows=[{'value': 77}])
    old_pv = policy_version()
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-06', owner='demo-content', stored_payload=_envelope(result, pv=old_pv),
    )
    bumped_policy = {
        role: (
            {'metrics': frozenset({'dau', 'new_users'}), 'tables': spec['tables']}
            if role == 'content' else spec
        )
        for role, spec in auth_mod.ROLE_POLICY.items()
    }
    monkeypatch.setattr(auth_mod, 'ROLE_POLICY', bumped_policy)
    assert policy_version() != old_pv

    with client:
        resp = client.get('/trace/trace-06', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, resp.text)
    _assert_no_secrets(resp.text, ('SECRET_POLICY_SQL', '77'))


@pytest.mark.parametrize('backend', ('sqlite_active', 'pg_active'))
def test_07_mid_request_policy_version_drift_blocks_persistence(tmp_path, monkeypatch, backend):
    """P3: policy_version drift mid-/ask returns 403 and MUST NOT persist answer trace or session plan."""
    monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '0')
    pg_state = _FakePgState() if backend == 'pg_active' else None
    app = create_app(
        root=tmp_path,
        warehouse=_PublishedWarehouse(),
        routing_enabled=True,
        knowledge_retriever=_DummyRetriever(),
        application_state=pg_state,
    )

    def drifting_route_ask(question, principal, warehouse, **kwargs):
        bumped_policy = {
            role: (
                {'metrics': frozenset({'dau', 'new_users'}), 'tables': spec['tables']}
                if role == 'content' else spec
            )
            for role, spec in auth_mod.ROLE_POLICY.items()
        }
        monkeypatch.setattr(auth_mod, 'ROLE_POLICY', bumped_policy)
        return _answer_result('dau', sql='SELECT DRIFT_SQL', rows=[{'value': 456}]), 'good-one'

    monkeypatch.setattr(question_service_mod, 'route_ask', drifting_route_ask)

    with TestClient(app) as client:
        resp = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'})

    assert resp.status_code == 403, (backend, resp.text)
    _assert_no_secrets(resp.text, ('DRIFT_SQL', '456'))

    if backend == 'sqlite_active':
        with sqlite3.connect(tmp_path / 'service.sqlite') as con:
            traces = con.execute('SELECT id, payload FROM traces').fetchall()
            sessions = con.execute('SELECT id, plan FROM sessions').fetchall()
        for _tid, raw in traces:
            assert 'DRIFT_SQL' not in raw
            assert '"behavior": "answer"' not in raw
        for _sid, plan_raw in sessions:
            assert json.loads(plan_raw) == {}
    else:
        for tid, rec in pg_state.traces.items():
            assert 'DRIFT_SQL' not in json.dumps(rec), tid
            assert rec['payload'].get('result', {}).get('behavior') != 'answer'
        for sid, srec in pg_state.sessions.items():
            assert srec['plan'] == {}, sid
        for call in pg_state.finish_calls:
            assert call['status'] != 'succeeded'


def test_08_concurrent_pg_conditional_finish_drift_fails_closed(tmp_path, monkeypatch):
    """Concurrent PG conditional finish returning 0 rows fails closed without overwriting trace/session."""
    executed: list[tuple[str, tuple]] = []

    class _FakeCursor:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class _FakeDb:
        def execute(self, sql, params=()):
            executed.append((sql, params))
            if 'UPDATE app_state.requests' in sql:
                # Simulate 0-row conditional update (expired lease / concurrent overwrite / drift).
                return _FakeCursor(None)
            return _FakeCursor(None)

    class _FakePool:
        @contextmanager
        def connection(self):
            yield _FakeDb()

    state = PgApplicationState.__new__(PgApplicationState)
    state._jsonb = lambda v: v
    state._pool = _FakePool()

    with pytest.raises(PermissionError, match='授权版本'):
        state.finish(
            'req-drift', 'sess-1', 'demo-content', {'behavior': 'answer'},
            status='succeeded', plan={'metric': 'dau'}, expected_policy_version='stale-policy-version',
        )
    assert len(executed) == 0

    with pytest.raises(RuntimeError, match='running state'):
        state.finish('req-1', 'sess-1', 'demo-content', {'behavior': 'answer'}, status='succeeded', plan={'metric': 'dau'})

    assert len(executed) == 1
    assert 'UPDATE app_state.requests' in executed[0][0]
    assert not any('INSERT INTO app_state.traces' in sql for sql, _ in executed)
    assert not any('UPDATE app_state.sessions' in sql for sql, _ in executed)

    # Also verify /ask API handles 0-row conditional finish failure with 503 without overwriting prior state.
    pg_state = _FakePgState(fail_finish=True, fail_finish_exc=RuntimeError('request no longer owns running state'))
    pg_state.traces['existing-t'] = {'owner': 'demo-content', 'payload': _envelope(_answer_result('dau'))}
    seeded_plan = {'metric': 'dau', 'policy_version': api_mod.policy_version()}
    pg_state.sessions['sess-keep'] = {'owner': 'demo-content', 'plan': dict(seeded_plan), 'updated': 10**12}

    app = create_app(
        root=tmp_path,
        warehouse=_PublishedWarehouse(),
        routing_enabled=True,
        knowledge_retriever=_DummyRetriever(),
        application_state=pg_state,
    )
    monkeypatch.setattr(question_service_mod, 'route_ask', lambda *a, **kw: (_answer_result('dau', sql='SELECT NEW_SQL'), 'good-one'))
    with TestClient(app) as client:
        resp = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '2026-01-01 日活', 'session_id': 'sess-keep'},
        )
    assert resp.status_code == 503, resp.text
    assert pg_state.sessions['sess-keep']['plan'] == seeded_plan
    assert 'existing-t' in pg_state.traces
    assert len(pg_state.traces) == 1


# ---------------------------------------------------------------------------
# 09 - 11: Multi-metric mixed authorization (P4: whole-trace 403, zero leakage)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_09_multi_metric_definitions_partial_unauthorized_whole_trace_403(tmp_path, monkeypatch, backend):
    """P4: definitions containing 1 allowed + 1 forbidden metric -> whole-trace 403, zero leakage."""
    result = _answer_result(
        'dau',
        sql='SELECT SECRET_MULTI_SQL',
        rows=[{'value': 999}],
        definitions={'dau': '日活跃用户', 'gross_pay': 'SECRET_GROSS_DEF'},
        citations=[{'source': 'SECRET_CITATION_DOC'}],
    )
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-09', owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get('/trace/trace-09', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, resp.text)
    _assert_no_secrets(resp.text, ('SECRET_MULTI_SQL', 'SECRET_GROSS_DEF', 'SECRET_CITATION_DOC', 'gross_pay', '999'))


@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_10_multi_metric_plan_metric_mismatch_unauthorized_403(tmp_path, monkeypatch, backend):
    """P4: allowed top-level metric + unauthorized plan.metric -> whole-trace 403 (no short-circuit bypass)."""
    result = _answer_result(
        'dau',
        plan={'metric': 'gross_pay', 'start': '2026-01-01', 'end': '2026-01-01'},
        sql='SELECT SECRET_PLAN_SQL',
        rows=[{'value': 654}],
    )
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id='trace-10', owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get('/trace/trace-10', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, resp.text)
    _assert_no_secrets(resp.text, ('SECRET_PLAN_SQL', 'gross_pay', '654'))


@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
@pytest.mark.parametrize('variant', ('partial_with_conflict', 'refuse_with_conflict'))
def test_11_multi_metric_partial_and_conflict_metrics_unauthorized_403(tmp_path, monkeypatch, backend, variant):
    """P4: partial result or conflict_metrics containing unauthorized metric -> whole-trace 403."""
    if variant == 'partial_with_conflict':
        result = _answer_result(
            'dau',
            partial=True,
            definitions={'dau': '日活跃用户'},
            conflict_metrics=['gross_pay'],
            sql='SELECT SECRET_PARTIAL_SQL',
            rows=[{'value': 321}],
            citations=[{'doc': 'SECRET_PARTIAL_CIT'}],
        )
    else:
        result = _metricless_result(
            'refuse',
            extra={'conflict_metrics': ['dau', 'ad_spend']},
        )
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=f'trace-11-{variant}', owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get(f'/trace/trace-11-{variant}', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, variant, resp.text)
    _assert_no_secrets(resp.text, ('SECRET_PARTIAL_SQL', 'SECRET_PARTIAL_CIT', 'gross_pay', 'ad_spend', '321'))


# ---------------------------------------------------------------------------
# 12 - 15: Legal metricless vs forbidden metricless vs legacy un-enveloped (P2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('behavior', ('refuse', 'clarify', 'hitl'))
@pytest.mark.parametrize('backend', ALL_FOUR_BACKENDS)
def test_12_legal_metricless_refuse_clarify_hitl_with_valid_envelope(tmp_path, monkeypatch, backend, behavior):
    """P2 + P1: enveloped legal metricless trace -> owner 200, non-admin 403, admin 200 active / 403 archive."""
    result = _metricless_result(behavior)
    tid = f'trace-12-{behavior}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        owner_resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
        other_resp = client.get(f'/trace/{tid}', headers=_auth_header('ads'))
        admin_resp = client.get(f'/trace/{tid}', headers=_auth_header('admin'))

    assert owner_resp.status_code == 200, (backend, behavior, owner_resp.text)
    if backend in ('sqlite_active', 'pg_active'):
        assert owner_resp.json()['behavior'] == behavior
        assert admin_resp.status_code == 200, (backend, behavior, admin_resp.text)
    else:
        assert owner_resp.json() == {
            'trace_id': tid,
            'source': 'sqlite_archive',
            'created': 100.0,
            'metrics': [],
            'behavior': behavior,
        }
        assert admin_resp.status_code == 403, (backend, behavior, admin_resp.text)
    assert other_resp.status_code == 403, (backend, behavior, other_resp.text)


@pytest.mark.parametrize('behavior', ('answer', 'error'))
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_13_metricless_answer_or_error_behavior_fail_closed_403(tmp_path, monkeypatch, backend, behavior):
    """P2: metricless record with behavior='answer' or 'error' MUST fail closed with 403."""
    if behavior == 'answer':
        result = _answer_result(None, plan={}, definitions={}, conflict_metrics=[], sql=None, rows=[])
    else:
        result = _metricless_result('error')
    tid = f'trace-13-{behavior}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, behavior, resp.text)


@pytest.mark.parametrize(
    'leak_case',
    (
        ('refuse', {'rows': [{'value': 42}]}),
        ('refuse', {'sql': 'SELECT * FROM dwd_orders'}),
        ('refuse', {'citations': [{'doc': 'secret_doc'}]}),
        ('clarify', {'definition': 'leaked definition text'}),
        ('hitl', {'hitl_case': {'case_id': 'hitl_case_001', 'metric': 'gross_pay'}}),
        ('refuse', {'unexpected_secret': 'leaked_extra_field'}),
    ),
)
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_14_metricless_with_leaked_fields_fail_closed_403(tmp_path, monkeypatch, backend, leak_case):
    """P2: metricless refuse/clarify/hitl with leaked rows/sql/citations/definition/hitl_case.metric/unknown keys -> 403."""
    behavior, extra = leak_case
    result = _metricless_result(behavior, extra=extra)
    tid = f'trace-14-{behavior}-{next(iter(extra))}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, leak_case, resp.text)
    _assert_no_secrets(resp.text, ('dwd_orders', 'secret_doc', 'leaked definition text', 'gross_pay', 'leaked_extra_field'))


@pytest.mark.parametrize(
    'legacy_kind,legacy_payload',
    (
        ('legacy_answer', {'behavior': 'answer', 'metric': 'dau', 'rows': [{'value': 123}], 'sql': 'SELECT 1'}),
        ('legacy_refuse', {'behavior': 'refuse', 'metric': None, 'rows': [], 'sql': None}),
        ('legacy_error', {'error': 'RuntimeError'}),
    ),
)
@pytest.mark.parametrize('backend', ('sqlite_active', 'sqlite_archive_rollback', 'pg_miss_archive_fallback'))
def test_15_legacy_unenveloped_sqlite_row_default_deny(tmp_path, monkeypatch, backend, legacy_kind, legacy_payload):
    """P2: legacy un-enveloped SQLite rows default-deny (403) on BOTH active and archive, without modifying DB."""
    tid = f'trace-15-{legacy_kind}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=legacy_payload,
    )
    db_path = tmp_path / 'service.sqlite'
    before_sha = hashlib.sha256(db_path.read_bytes()).digest()
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    after_sha = hashlib.sha256(db_path.read_bytes()).digest()

    assert resp.status_code == 403, (backend, legacy_kind, resp.text)
    assert before_sha == after_sha


# ---------------------------------------------------------------------------
# 16 - 18: Corrupted / malformed metadata fail-closed (403 or 503, zero 500/200)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'corrupt_kind,corrupt_payload',
    (
        ('invalid_json', '{not-valid-json'),
        ('json_list', [1, 2, 3]),
        ('json_int', 12345),
        ('json_null', None),
        ('json_str', 'plain-string'),
    ),
)
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_16_corrupted_json_and_non_dict_payload_fail_closed(tmp_path, monkeypatch, backend, corrupt_kind, corrupt_payload):
    if backend == 'pg_active' and corrupt_kind == 'invalid_json':
        raw_payload = '{not-valid-json'
    else:
        raw_payload = corrupt_payload
    tid = f'trace-16-{corrupt_kind}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=raw_payload,
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code in (403, 503), (backend, corrupt_kind, resp.status_code, resp.text)


@pytest.mark.parametrize(
    'envelope_kind,bad_envelope',
    (
        ('missing_policy_version', {'result': _answer_result('dau')}),
        ('none_policy_version', {'policy_version': None, 'result': _answer_result('dau')}),
        ('int_policy_version', {'policy_version': 12345, 'result': _answer_result('dau')}),
        ('empty_policy_version', {'policy_version': '', 'result': _answer_result('dau')}),
        ('list_result', {'policy_version': 'pv_placeholder', 'result': ['not', 'a', 'dict']}),
        ('none_result', {'policy_version': 'pv_placeholder', 'result': None}),
    ),
)
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_17_malformed_envelope_policy_version_and_result_fail_closed(tmp_path, monkeypatch, backend, envelope_kind, bad_envelope):
    payload = dict(bad_envelope)
    if payload.get('policy_version') == 'pv_placeholder':
        payload['policy_version'] = policy_version()
    tid = f'trace-17-{envelope_kind}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=payload,
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code in (403, 503), (backend, envelope_kind, resp.status_code, resp.text)


@pytest.mark.parametrize(
    'field_kind,bad_overrides',
    (
        ('definitions_unhashable_list', {'definitions': [{'bad': 1}]}),
        ('definitions_string', {'definitions': 'dau'}),
        ('definitions_empty_key', {'definitions': {'': 'empty'}}),
        ('conflict_metrics_unhashable', {'conflict_metrics': [{'bad': 1}]}),
        ('conflict_metrics_string', {'conflict_metrics': 'gross_pay'}),
        ('plan_string', {'plan': 'not-a-dict'}),
        ('plan_list', {'plan': ['bad']}),
        ('metric_dict', {'metric': {'bad': 1}, 'plan': {}}),
        ('metric_empty_string', {'metric': '', 'plan': {}}),
        ('behavior_unhashable_list', {'behavior': ['refuse'], 'metric': None, 'plan': {}, 'definitions': {}, 'conflict_metrics': []}),
        ('behavior_unhashable_dict', {'behavior': {'bad': 1}, 'metric': None, 'plan': {}, 'definitions': {}, 'conflict_metrics': []}),
    ),
)
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_18_malformed_nested_metric_fields_unhashable_and_wrong_types_fail_closed(tmp_path, monkeypatch, backend, field_kind, bad_overrides):
    result = _answer_result('dau')
    result.update(bad_overrides)
    tid = f'trace-18-{field_kind}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code in (403, 503), (backend, field_kind, resp.status_code, resp.text)


# ---------------------------------------------------------------------------
# 19 - 22: PG vs Archive fallback, PG 503 no fallback, 404, and /ask roundtrip
# ---------------------------------------------------------------------------


def test_19_pg_active_hit_vs_pg_miss_archive_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '0')
    pg_state = _FakePgState()
    pg_result = _answer_result('dau', sql='SELECT FROM_PG', rows=[{'value': 100}])
    archive_same_id = _answer_result('dau', sql='SELECT FROM_ARCHIVE', rows=[{'value': 200}])
    archive_only = _answer_result('dau', sql='SELECT ARCHIVE_ONLY', rows=[{'value': 300}])

    pg_state.traces['tid-both'] = {'owner': 'demo-content', 'payload': _envelope(pg_result)}
    _seed_sqlite_trace(tmp_path, 'tid-both', 'demo-content', _envelope(archive_same_id), created=111.0)
    _seed_sqlite_trace(tmp_path, 'tid-archive-only', 'demo-content', _envelope(archive_only), created=222.0)

    app = create_app(
        root=tmp_path,
        warehouse=_PublishedWarehouse(),
        routing_enabled=True,
        knowledge_retriever=_DummyRetriever(),
        application_state=pg_state,
    )
    with TestClient(app) as client:
        hit_resp = client.get('/trace/tid-both', headers=_auth_header('content'))
        miss_fallback = client.get('/trace/tid-archive-only', headers=_auth_header('content'))
        both_miss = client.get('/trace/tid-none', headers=_auth_header('content'))

    assert hit_resp.status_code == 200, hit_resp.text
    assert hit_resp.json()['sql'] == 'SELECT FROM_PG'
    assert hit_resp.json()['rows'] == [{'value': 100}]

    assert miss_fallback.status_code == 200, miss_fallback.text
    assert miss_fallback.json() == {
        'trace_id': 'tid-archive-only',
        'source': 'sqlite_archive',
        'created': 222.0,
        'metrics': ['dau'],
        'behavior': 'answer',
    }
    assert both_miss.status_code == 404


def test_20_pg_get_trace_exception_returns_503_no_archive_fallback(tmp_path, monkeypatch):
    """When PG get_trace raises, API MUST return 503 and MUST NOT fall back to SQLite archive."""
    monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '0')
    pg_state = _FakePgState(fail_get_trace=True)
    archive_res = _answer_result('dau', sql='SELECT ARCHIVE_SHOULD_NOT_SERVE', rows=[{'value': 999}])
    _seed_sqlite_trace(tmp_path, 'tid-fallback-trap', 'demo-content', _envelope(archive_res), created=333.0)

    app = create_app(
        root=tmp_path,
        warehouse=_PublishedWarehouse(),
        routing_enabled=True,
        knowledge_retriever=_DummyRetriever(),
        application_state=pg_state,
    )
    with TestClient(app) as client:
        resp = client.get('/trace/tid-fallback-trap', headers=_auth_header('content'))

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body['detail'] == '应用状态库不可用'
    assert body['error_code'] == 'STATE_STORE_UNAVAILABLE'
    assert 'sqlite_archive' not in resp.text


@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_21_nonexistent_trace_returns_404(tmp_path, monkeypatch, backend):
    client, _ = _make_backend_client(tmp_path, monkeypatch, backend)
    with client:
        anon_resp = client.get('/trace/does-not-exist-123')
        auth_resp = client.get('/trace/does-not-exist-123', headers=_auth_header('content'))
    assert anon_resp.status_code == 401
    assert auth_resp.status_code == 404
    assert auth_resp.json()['error_code'] == 'TRACE_NOT_FOUND'


@pytest.mark.parametrize('backend', ('sqlite_active', 'pg_active'))
def test_22_ask_end_to_end_write_read_authorization_roundtrip(tmp_path, monkeypatch, backend):
    """End-to-end offline /ask -> /trace roundtrip verifying SQLite/PG envelope write & P1/P2/P4 reads."""
    wh = Warehouse(tmp_path / 'wh', storage='local')
    wh.build(profile='smoke', batch_id='good-one')

    pg_state = _FakePgState() if backend == 'pg_active' else None
    app_root = tmp_path / 'app'
    app_root.mkdir(parents=True, exist_ok=True)
    app = create_app(
        root=app_root,
        warehouse=wh,
        routing_enabled=True,
        knowledge_retriever=_DummyRetriever(),
        application_state=pg_state,
    )

    with TestClient(app) as client:
        # 1. Authorized workflow answer
        ans = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'})
        assert ans.status_code == 200, ans.text
        ans_body = ans.json()
        assert ans_body['behavior'] == 'answer'
        assert ans_body['metric'] == 'dau'
        ans_tid = ans_body['trace_id']

        # 2. Mixed-permission pre-routing refusal (legal metricless refuse)
        ref = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活跃用户和消耗'})
        assert ref.status_code == 200, ref.text
        ref_body = ref.json()
        assert ref_body['behavior'] == 'refuse'
        ref_tid = ref_body['trace_id']

        # 3. HITL escalation (legal metricless hitl)
        hitl = client.post('/ask', headers=_auth_header('content'), json={'question': '转人工处理'})
        assert hitl.status_code == 200, hitl.text
        hitl_body = hitl.json()
        assert hitl_body['behavior'] == 'hitl'
        hitl_tid = hitl_body['trace_id']

        # Active reads: owner=200, cross-owner non-admin=403, admin=200
        for tid, expected in ((ans_tid, ans_body), (ref_tid, ref_body), (hitl_tid, hitl_body)):
            own_r = client.get(f'/trace/{tid}', headers=_auth_header('content'))
            other_r = client.get(f'/trace/{tid}', headers=_auth_header('ads'))
            admin_r = client.get(f'/trace/{tid}', headers=_auth_header('admin'))
            assert own_r.status_code == 200, (backend, tid, own_r.text)
            assert own_r.json() == expected
            assert other_r.status_code == 403, (backend, tid, other_r.text)
            assert admin_r.status_code == 200, (backend, tid, admin_r.text)

    # Verify envelope structure persisted in storage
    if backend == 'sqlite_active':
        with sqlite3.connect(app_root / 'service.sqlite') as con:
            rows = dict(con.execute('SELECT id, payload FROM traces').fetchall())
        for tid in (ans_tid, ref_tid, hitl_tid):
            stored = json.loads(rows[tid])
            assert isinstance(stored, dict)
            assert stored.get('policy_version') == policy_version(), (tid, stored.keys())
            assert isinstance(stored.get('result'), dict), (tid, stored.keys())
    else:
        for tid in (ans_tid, ref_tid, hitl_tid):
            stored = pg_state.traces[tid]['payload']
            assert stored.get('policy_version') == policy_version()
            assert isinstance(stored.get('result'), dict)

    # Archive read check for SQLite-backed writes (owner=200 sanitized summary, admin=403)
    if backend == 'sqlite_active':
        monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '1')
        archive_app = create_app(
            root=app_root,
            warehouse=wh,
            routing_enabled=True,
            knowledge_retriever=_DummyRetriever(),
        )
        with TestClient(archive_app) as archive_client:
            for tid, expected_metrics, expected_behavior in (
                (ans_tid, ['dau'], 'answer'),
                (ref_tid, [], 'refuse'),
                (hitl_tid, [], 'hitl'),
            ):
                arch_own = archive_client.get(f'/trace/{tid}', headers=_auth_header('content'))
                arch_admin = archive_client.get(f'/trace/{tid}', headers=_auth_header('admin'))
                assert arch_own.status_code == 200, (tid, arch_own.text)
                assert arch_own.json()['source'] == 'sqlite_archive'
                assert arch_own.json()['metrics'] == expected_metrics
                assert arch_own.json()['behavior'] == expected_behavior
                assert arch_admin.status_code == 403, (tid, arch_admin.text)



# ---------------------------------------------------------------------------
# 23: Supplement-01 — Metricless content & nested-structure attacks (Fail-Closed)
# ---------------------------------------------------------------------------


_METRICLESS_ATTACK_VECTORS = (
    (
        'v1_refuse_sensitive_answer',
        'refuse',
        {'answer': 'SYNTH_SENSITIVE_BIZ_RESULT_9001: revenue=12345'},
        'SYNTH_SENSITIVE_BIZ_RESULT_9001',
    ),
    (
        'v2_clarify_unauth_metric_answer',
        'clarify',
        {'answer': 'SYNTH_UNAUTH_METRIC_GROSS_PAY_9002 definition: sum(gross_pay)'},
        'SYNTH_UNAUTH_METRIC_GROSS_PAY_9002',
    ),
    (
        'v3_hitl_sql_answer',
        'hitl',
        {'answer': 'SELECT SYNTH_SQL_LEAK_9003 FROM dwd_orders'},
        'SYNTH_SQL_LEAK_9003',
    ),
    (
        'v4_trace_nested_rows',
        'refuse',
        {'trace': [{'step': 'complete', 'route': 'refuse', 'rows': [{'val': 'SYNTH_TRACE_ROWS_9004'}]}]},
        'SYNTH_TRACE_ROWS_9004',
    ),
    (
        'v5_trace_nested_sql',
        'refuse',
        {'trace': [{'step': 'complete', 'route': 'refuse', 'sql': 'SELECT SYNTH_TRACE_SQL_9005'}]},
        'SYNTH_TRACE_SQL_9005',
    ),
    (
        'v6a_trace_unauth_metric',
        'refuse',
        {'trace': [{'step': 'metric_resolution', 'metric': 'gross_pay'}]},
        'gross_pay',
    ),
    (
        'v6b_trace_requested_metrics',
        'refuse',
        {'trace': [{'step': 'knowledge_diag', 'requested_metrics': ['gross_pay'], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}]},
        'gross_pay',
    ),
    (
        'v7a_plan_nested_illegal',
        'clarify',
        {'plan': {'start': {'nested': 'SYNTH_PLAN_LEAK_9007'}}},
        'SYNTH_PLAN_LEAK_9007',
    ),
    (
        'v7b_hitl_case_nested_illegal',
        'hitl',
        {'hitl_case': {'case_id': 'hitl_case_001', 'reason_code': ['SYNTH_HITL_LEAK_9007']}},
        'SYNTH_HITL_LEAK_9007',
    ),
    (
        'v8a_error_category_dict',
        'refuse',
        {'error_category': {'leak': 'SYNTH_ERR_LEAK_9008'}},
        'SYNTH_ERR_LEAK_9008',
    ),
    (
        'v8b_missing_params_nested',
        'clarify',
        {'missing_params': [{'sql': 'SYNTH_MISSING_9008'}]},
        'SYNTH_MISSING_9008',
    ),
    (
        'v8c_degraded_secret',
        'refuse',
        {'degraded': ['SYNTH_DEGRADED_9008']},
        'SYNTH_DEGRADED_9008',
    ),
    (
        'v8d_rerank_nested',
        'refuse',
        {'rerank': {'raw': 'SYNTH_RERANK_9008'}},
        'SYNTH_RERANK_9008',
    ),
    (
        'v8e_conflict_reason_text',
        'refuse',
        {'conflict_reason': 'SYNTH_CONFLICT_9008'},
        'SYNTH_CONFLICT_9008',
    ),
    (
        'v8f_route_list',
        'refuse',
        {'route': ['SYNTH_ROUTE_9008']},
        'SYNTH_ROUTE_9008',
    ),
)


@pytest.mark.parametrize('vector_id,behavior,extra,marker', _METRICLESS_ATTACK_VECTORS, ids=[v[0] for v in _METRICLESS_ATTACK_VECTORS])
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_23_metricless_content_and_nested_structure_attacks_fail_closed(
    tmp_path, monkeypatch, backend, vector_id, behavior, extra, marker
):
    """Supplement-01: metricless traces carrying arbitrary answer/nested trace/plan/hitl/metadata secrets -> 403."""
    result = _metricless_result(behavior, extra=extra)
    tid = f'trace-23-{vector_id}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, vector_id, resp.status_code, resp.text)
    _assert_no_secrets(resp.text, (marker,))



# ---------------------------------------------------------------------------
# 24: Supplement-02 — Trace step unhashable & invalid type boundaries
# ---------------------------------------------------------------------------


_TRACE_STEP_TYPE_CASES = (
    # hitl_case.status (agent/trace_auth.py:388)
    ('hitl_status_list', 'hitl', lambda v: {'step': 'hitl_case', 'case_id': 'hitl_case_001', 'status': ['pending'], 'reason_code': 'explicit_user_handoff'}),
    ('hitl_status_dict', 'hitl', lambda v: {'step': 'hitl_case', 'case_id': 'hitl_case_001', 'status': {'bad': 1}, 'reason_code': 'explicit_user_handoff'}),
    ('hitl_status_int', 'hitl', lambda v: {'step': 'hitl_case', 'case_id': 'hitl_case_001', 'status': 123, 'reason_code': 'explicit_user_handoff'}),
    ('hitl_status_bool', 'hitl', lambda v: {'step': 'hitl_case', 'case_id': 'hitl_case_001', 'status': True, 'reason_code': 'explicit_user_handoff'}),
    ('hitl_status_bad_str', 'hitl', lambda v: {'step': 'hitl_case', 'case_id': 'hitl_case_001', 'status': 'invalid_status', 'reason_code': 'explicit_user_handoff'}),
    # knowledge_diag.intent (agent/trace_auth.py:401)
    ('diag_intent_list', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': ['unresolved'], 'resolution_method': 'none', 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_intent_dict', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': {'bad': 1}, 'resolution_method': 'none', 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_intent_int', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 123, 'resolution_method': 'none', 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_intent_bool', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': True, 'resolution_method': 'none', 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_intent_bad_str', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'invalid_intent', 'resolution_method': 'none', 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    # knowledge_diag.resolution_method (agent/trace_auth.py:403)
    ('diag_method_list', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': ['none'], 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_method_dict', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': {'bad': 1}, 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_method_int', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': 123, 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_method_bool', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': True, 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_method_bad_str', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': 'invalid_method', 'reason_code': 'INTENT_UNRESOLVED', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    # knowledge_diag.reason_code (agent/trace_auth.py:405)
    ('diag_reason_list', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': 'none', 'reason_code': ['INTENT_UNRESOLVED'], 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_reason_dict', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': 'none', 'reason_code': {'bad': 1}, 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_reason_int', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': 'none', 'reason_code': 123, 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_reason_bool', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': 'none', 'reason_code': True, 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
    ('diag_reason_bad_str', 'refuse', lambda v: {'step': 'knowledge_diag', 'intent': 'unresolved', 'resolution_method': 'none', 'reason_code': 'INVALID_REASON', 'requested_metrics': [], 'retrieved_chunks': [], 'authorized_target_chunks': [], 'valid_citations': []}),
)

_BOOL_INT_COERCION_CASES = (
    ('pre_send_blocked_int1', {'trace': [{'step': 'pre_send_rbac', 'accepted': False, 'blocked': 1}]}),
    ('conflict_int0', {'conflict': 0}),
    ('partial_int0', {'partial': 0}),
)


@pytest.mark.parametrize('case_id,behavior,step_builder', _TRACE_STEP_TYPE_CASES, ids=[c[0] for c in _TRACE_STEP_TYPE_CASES])
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_24a_trace_step_unhashable_and_invalid_types_fail_closed(
    tmp_path, monkeypatch, backend, case_id, behavior, step_builder
):
    """Supplement-02: unhashable/invalid trace step enum fields MUST fail closed with 403 (never TypeError/500/503)."""
    if behavior == 'refuse':
        result = _metricless_result(
            'refuse',
            extra={'answer': '知识库中没有相关说明。', 'trace': [step_builder(None)]},
        )
        result.pop('behavior_source', None)
        result.pop('error_category', None)
    else:
        result = _metricless_result('hitl', extra={'trace': [step_builder(None)]})
    tid = f'trace-24a-{case_id}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, case_id, resp.status_code, resp.text)


@pytest.mark.parametrize('case_id,extra', _BOOL_INT_COERCION_CASES, ids=[c[0] for c in _BOOL_INT_COERCION_CASES])
@pytest.mark.parametrize('backend', THREE_CORE_BACKENDS)
def test_24b_bool_int_coercion_in_metricless_flags_fail_closed(tmp_path, monkeypatch, backend, case_id, extra):
    """Supplement-02: integer 0/1 in bool-only allowlist slots MUST fail closed with 403 (no True==1 / False==0 bypass)."""
    result = _metricless_result('refuse', extra=extra)
    tid = f'trace-24b-{case_id}'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, backend,
        trace_id=tid, owner='demo-content', stored_payload=_envelope(result),
    )
    with client:
        resp = client.get(f'/trace/{tid}', headers=_auth_header('content'))
    assert resp.status_code == 403, (backend, case_id, resp.status_code, resp.text)


def test_25_pair_trace_role_downgrade_and_history_scope(tmp_path, monkeypatch):
    """Dual-metric /compare traces check pair_plan + reference metrics and _history_scope."""
    pair_result = {
        'behavior': 'answer',
        'route': 'pair',
        'metric': 'new_users',
        'reference': {'metric': 'dau', 'behavior': 'answer', 'rows': [{'value': 2}]},
        'pair_plan': {'metrics': ['dau', 'new_users']},
        'plan': {'metric': 'new_users', 'pair': {'metrics': ['dau', 'new_users']}},
        'rows': [{'value': 3}],
        'sql': 'SELECT PAIR_SQL',
        'answer': '双指标对比完成。',
        '_history_scope': ['content', policy_version()],
    }
    tid = 'trace-25-pair'
    client, _ = _make_backend_client(
        tmp_path, monkeypatch, 'sqlite_active',
        trace_id=tid, owner='demo-content', stored_payload=_envelope(pair_result),
    )
    with client:
        ok = client.get(f'/trace/{tid}', headers=_auth_header('content'))
        assert ok.status_code == 200
        assert '_history_scope' not in ok.json()
        # Revoke reference metric ('dau') -> fail closed 403 even if primary metric ('new_users') stays allowed.
        monkeypatch.setattr(api_mod, 'allowed_metric', lambda user, code: code == 'new_users')
        assert client.get(f'/trace/{tid}', headers=_auth_header('content')).status_code == 403
        # Bad _history_scope type -> fail closed 403.
        bad_scope = dict(pair_result, _history_scope=['ads', policy_version()])
    client2, _ = _make_backend_client(
        tmp_path, monkeypatch, 'sqlite_active',
        trace_id='trace-25-scope', owner='demo-content', stored_payload=_envelope(bad_scope),
    )
    with client2:
        assert client2.get('/trace/trace-25-scope', headers=_auth_header('content')).status_code == 403


def test_26_post_retrieval_metricless_rag_refuse_replay_and_chunk_metric_guard(tmp_path, monkeypatch):
    """P1 post-retrieval metricless RAG refusals replay when safe, and fail closed if chunk metric is unauthorized."""
    safe_rag_refuse = {
        'behavior': 'refuse',
        'route': 'rag',
        'metric': None,
        'rows': [],
        'citations': [],
        'answer': '知识库中没有相关说明。',
        'index_id': 'idx-rag-1',
        'degraded': ['dense_timeout'],
        'rerank': {'enabled': True, 'applied': False, 'candidate_count': 0, 'fallback_reason': 'rerank_timeout'},
        'trace': [
            {'step': 'knowledge', 'index_id': 'idx-rag-1', 'degraded': ['dense_timeout'], 'hits': 2},
            {
                'step': 'knowledge_diag',
                'intent': 'metric_explain',
                'requested_metrics': [],
                'resolution_method': 'semantic_candidate_ambiguous',
                'retrieved_chunks': [{'chunk_id': 'c1', 'metric': 'dau', 'source_type': 'authoritative'}],
                'authorized_target_chunks': [],
                'valid_citations': [],
                'reason_code': 'METRIC_AMBIGUOUS',
            },
        ],
    }
    (tmp_path / 'safe').mkdir()
    client, _ = _make_backend_client(
        tmp_path / 'safe', monkeypatch, 'sqlite_active',
        trace_id='trace-26-ok', owner='demo-content', stored_payload=_envelope(safe_rag_refuse),
    )
    with client:
        assert client.get('/trace/trace-26-ok', headers=_auth_header('content')).status_code == 200

    unauth_chunk_refuse = dict(safe_rag_refuse)
    unauth_chunk_refuse['trace'] = [
        safe_rag_refuse['trace'][0],
        dict(safe_rag_refuse['trace'][1], retrieved_chunks=[{'chunk_id': 'c2', 'metric': 'gross_pay', 'source_type': 'authoritative'}]),
    ]
    (tmp_path / 'unauth').mkdir()
    client2, _ = _make_backend_client(
        tmp_path / 'unauth', monkeypatch, 'sqlite_active',
        trace_id='trace-26-bad', owner='demo-content', stored_payload=_envelope(unauth_chunk_refuse),
    )
    with client2:
        assert client2.get('/trace/trace-26-bad', headers=_auth_header('content')).status_code == 403

    # Negative metadata leakage checks on metricless RAG traces: invalid source_type, forbidden chunk keys, bad rerank reason
    bad_source = dict(safe_rag_refuse)
    bad_source['trace'] = [
        safe_rag_refuse['trace'][0],
        dict(safe_rag_refuse['trace'][1], retrieved_chunks=[{'chunk_id': 'c3', 'metric': 'dau', 'source_type': 'SECRET_TAG'}]),
    ]
    bad_chunk_key = dict(safe_rag_refuse)
    bad_chunk_key['trace'] = [
        safe_rag_refuse['trace'][0],
        dict(safe_rag_refuse['trace'][1], retrieved_chunks=[{'chunk_id': 'c4', 'metric': 'dau', 'source_type': 'authoritative', 'text': 'secret'}]),
    ]
    bad_rerank = dict(safe_rag_refuse, rerank={'enabled': True, 'applied': False, 'candidate_count': 0, 'fallback_reason': 'CUSTOM_SECRET'})
    for idx, bad_rec in enumerate((bad_source, bad_chunk_key, bad_rerank)):
        d = tmp_path / f'leak_{idx}'
        d.mkdir()
        c_leak, _ = _make_backend_client(
            d, monkeypatch, 'sqlite_active',
            trace_id=f'trace-26-leak-{idx}', owner='demo-content', stored_payload=_envelope(bad_rec),
        )
        with c_leak:
            assert c_leak.get(f'/trace/trace-26-leak-{idx}', headers=_auth_header('content')).status_code == 403


def test_27_visible_now_and_trace_reject_abnormal_route_with_pair_fields(tmp_path, monkeypatch):
    """Task B: visible_now (GET /history) and GET /trace must fail closed when route != 'pair' yet pair fields carry unauthorized metrics."""
    abnormal_pair = {
        'behavior': 'answer',
        'route': 'single',
        'session_id': 'sess-27-abn',
        'metric': 'dau',
        'plan': {'metric': 'dau', 'pair': {'metrics': ['dau', 'gross_pay']}},
        'rows': [{'value': 1}],
        'sql': 'SELECT 1',
        'answer': '异常组合测试。',
        '_history_scope': ['content', policy_version()],
    }
    abnormal_dir = tmp_path / 'abn'
    abnormal_dir.mkdir()
    c_abn, _ = _make_backend_client(
        abnormal_dir, monkeypatch, 'sqlite_active',
        trace_id='trace-27-abn', owner='demo-content', stored_payload=_envelope(abnormal_pair),
    )
    with c_abn:
        assert c_abn.get('/trace/trace-27-abn', headers=_auth_header('content')).status_code == 403
        assert c_abn.get('/history', headers=_auth_header('content')).json() == []

    # Valid authorized pair trace remains visible in /history
    valid_pair = {
        'behavior': 'answer',
        'route': 'pair',
        'session_id': 'sess-27-ok',
        'metric': 'new_users',
        'reference': {'metric': 'dau', 'behavior': 'answer', 'rows': [{'value': 2}]},
        'pair_plan': {'metrics': ['dau', 'new_users']},
        'plan': {'metric': 'new_users', 'pair': {'metrics': ['dau', 'new_users']}},
        'rows': [{'value': 3}],
        'sql': 'SELECT PAIR_SQL',
        'answer': '双指标对比完成。',
        '_history_scope': ['content', policy_version()],
    }
    valid_dir = tmp_path / 'val'
    valid_dir.mkdir()
    c_val, _ = _make_backend_client(
        valid_dir, monkeypatch, 'sqlite_active',
        trace_id='trace-27-ok', owner='demo-content', stored_payload=_envelope(valid_pair),
    )
    with c_val:
        hist = c_val.get('/history', headers=_auth_header('content')).json()
        assert [item['trace_id'] for item in hist] == ['trace-27-ok']
