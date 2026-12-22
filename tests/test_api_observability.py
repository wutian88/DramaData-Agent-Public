from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import threading
import time
import urllib.error

from fastapi.testclient import TestClient
import pytest

from agent import auth, observability as obs
from agent.api import create_app
from agent.llm import CompatibleLLM
from governance.alert_rules import AlertEvaluator, AlertRule, run_poller
from warehouse.engine import Warehouse


def _write_auth_config(path: Path, entries: list[tuple[str, str, str]]) -> None:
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


def _make_warehouse(tmp_path: Path) -> Warehouse:
    wh = Warehouse(tmp_path, storage='local')
    wh.build(profile='smoke', batch_id='good-one')
    return wh


class _FakePgState:
    """In-memory duck-typed PgApplicationState for isolated fault injection."""

    def __init__(self, *, fail_get_session=False, fail_begin=False, fail_finish=False, busy=False):
        self.fail_get_session = fail_get_session
        self.fail_begin = fail_begin
        self.fail_finish = fail_finish
        self.busy = busy
        self.sessions = {}
        self.requests = {}
        self.traces = {}
        self.cases = {}

    def close(self):
        return None

    def get_session(self, session_id):
        if self.fail_get_session:
            raise RuntimeError('pg get_session down')
        return self.sessions.get(session_id)

    def begin(self, request_id, session_id, owner, now):
        from agent.application_state import SessionBusy
        if self.busy:
            raise SessionBusy()
        if self.fail_begin:
            raise RuntimeError('pg begin down')
        self.sessions.setdefault(session_id, {'owner': owner, 'plan': {}, 'updated': now})
        self.requests[request_id] = {'session_id': session_id, 'owner': owner, 'status': 'running'}

    def finish(self, request_id, session_id, owner, payload, *, status, plan=None):
        if self.fail_finish:
            raise RuntimeError('pg finish down')
        self.requests[request_id]['status'] = status
        self.traces[request_id] = {'owner': owner, 'payload': {'policy_version': auth.policy_version(), 'result': payload}}
        if plan is not None:
            self.sessions[session_id]['plan'] = plan

    def get_trace(self, trace_id):
        return self.traces.get(trace_id)

    def create_or_get(self, principal, *, idempotency_key=None, reason_code, route, metric=None):
        cid = 'hitl_' + (idempotency_key or 'auto')
        rec = {'case_id': cid, 'status': 'pending', 'reason_code': reason_code, 'route': route, 'metric': metric, 'owner': principal.user_id}
        self.cases[cid] = rec
        return rec, False

    def get_case(self, case_id, principal):
        rec = self.cases.get(case_id)
        if rec and rec['owner'] != principal.user_id:
            raise PermissionError('forbidden')
        return rec


class _LogCapture:
    def __init__(self):
        self.lines = []
        self._stream = io.StringIO()
        self._handler = logging.StreamHandler(self._stream)
        self._handler.setFormatter(obs._JsonFormatter())

    def __enter__(self):
        logger = obs.get_logger()
        logger.addHandler(self._handler)
        return self

    def __exit__(self, *_args):
        obs.get_logger().removeHandler(self._handler)
        self.lines = [json.loads(line) for line in self._stream.getvalue().splitlines() if line.strip()]

    def find_by_request_id(self, request_id: str) -> list[dict]:
        return [item for item in self.lines if item.get('request_id') == request_id]


def test_task1_unified_errors_request_id_and_log_correlation(tmp_path, monkeypatch):
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.delenv('DRAMA_AUTH_CONFIG', raising=False)
    obs.REGISTRY.reset()
    wh = _make_warehouse(tmp_path)
    app = create_app(tmp_path, storage='local', warehouse=wh)

    @app.get('/__boom')
    def _boom():
        raise RuntimeError('secret_dsn=postgres://user:pass@localhost/db')

    client = TestClient(app)
    headers_admin = {'Authorization': 'Bearer demo-admin'}
    headers_content = {'Authorization': 'Bearer demo-content'}

    with _LogCapture() as logs:
        # 1. Success (200)
        r_ok = client.post('/ask', headers=headers_admin, json={'question': '最近7天DAU是多少'})
        assert r_ok.status_code == 200
        rid_ok = r_ok.headers['X-Request-ID']
        assert r_ok.json()['behavior'] == 'answer'
        assert 'request_id' not in r_ok.json()
        # trace matches /ask verbatim
        tid_ok = r_ok.json()['trace_id']
        r_trace = client.get(f'/trace/{tid_ok}', headers=headers_admin)
        assert r_trace.status_code == 200
        assert r_trace.json() == r_ok.json()

        # 2. Anonymous 401
        r_401 = client.get('/metrics')
        assert r_401.status_code == 401
        b_401 = r_401.json()
        assert b_401['error_code'] == 'AUTH_REQUIRED'
        assert b_401['request_id'] == r_401.headers['X-Request-ID']

        # 3. Forbidden 403
        r_403 = client.get(f'/trace/{tid_ok}', headers=headers_content)
        assert r_403.status_code == 403
        assert r_403.json()['error_code'] == 'TRACE_FORBIDDEN'
        assert r_403.json()['request_id'] == r_403.headers['X-Request-ID']

        # 4. Unknown route 404
        r_404 = client.get('/no-such-route', headers=headers_admin)
        assert r_404.status_code == 404
        assert r_404.json()['error_code'] == 'ROUTE_NOT_FOUND'
        assert r_404.json()['request_id'] == r_404.headers['X-Request-ID']

        # 5. Validation 422 (extra field + empty question) without echoing raw question/secret
        r_422 = client.post('/ask', headers=headers_admin, json={'question': 'secret_q', 'extra_field': 'secret_val'})
        assert r_422.status_code == 422
        b_422 = r_422.json()
        assert b_422['error_code'] == 'VALIDATION_FAILED'
        assert isinstance(b_422['detail'], list)
        assert b_422['request_id'] == r_422.headers['X-Request-ID']
        assert 'secret_val' not in r_422.text
        assert 'secret_q' not in r_422.text

        # 6. Unhandled 500 without leaking exception detail / DSN
        r_500 = client.get('/__boom')
        assert r_500.status_code == 500
        b_500 = r_500.json()
        assert b_500['error_code'] == 'INTERNAL_ERROR'
        assert b_500['request_id'] == r_500.headers['X-Request-ID']
        assert 'postgres://' not in r_500.text
        assert 'pass' not in r_500.text

        # 7. Concurrent requests get distinct request_ids
        def _call(i):
            return client.post('/ask', headers=headers_admin, json={'question': f'最近7天DAU是多少 #{i}'})

        with ThreadPoolExecutor(max_workers=4) as pool:
            res_list = list(pool.map(_call, range(6)))
        rids = [r.headers['X-Request-ID'] for r in res_list]
        assert len(set(rids)) == 6

    # Verify log correlation and zero sensitive leakage
    raw_logs = json.dumps(logs.lines, ensure_ascii=False)
    assert 'demo-admin' not in raw_logs
    assert 'postgres://' not in raw_logs
    assert '最近7天DAU是多少' not in raw_logs
    for rid in (rid_ok, b_401['request_id'], r_403.json()['request_id'], r_404.json()['request_id'], b_422['request_id'], b_500['request_id']):
        matched = logs.find_by_request_id(rid)
        assert matched, f'missing logs for request_id={rid}'
    stages = {item['stage'] for item in logs.find_by_request_id(rid_ok)
              if item.get('event') == 'ask.stage'}
    assert {'catalog', 'intent', 'compile', 'execution', 'database', 'persistence'} <= stages
    ask_logs = [item for item in logs.find_by_request_id(rid_ok) if item.get('event') == 'ask.trace']
    assert len(ask_logs) == 1
    assert ask_logs[0]['trace_id'] == tid_ok
    assert ask_logs[0]['persistence'] == 'persisted'


def test_task1_409_429_503_and_dual_backend_trace_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setenv('MAX_CONCURRENT_QUERIES', '1')
    obs.REGISTRY.reset()
    wh = _make_warehouse(tmp_path)

    # SQLite success & failure paths
    app_sqlite = create_app(tmp_path, storage='local', warehouse=wh)
    client_sq = TestClient(app_sqlite)
    headers = {'Authorization': 'Bearer demo-admin'}

    with _LogCapture() as logs_sq:
        r_sq_ok = client_sq.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'})
        assert r_sq_ok.status_code == 200
        rid_sq_ok = r_sq_ok.headers['X-Request-ID']

        monkeypatch.setattr('agent.api.ask', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('db_secret_crash')))
        r_sq_fail = client_sq.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'})
        assert r_sq_fail.status_code == 503
        b_sq_fail = r_sq_fail.json()
        assert b_sq_fail['error_code'] == 'REQUEST_INCOMPLETE'
        assert b_sq_fail['trace_id'] == b_sq_fail['detail']['trace_id']
        assert b_sq_fail['request_id'] == r_sq_fail.headers['X-Request-ID']
        assert 'db_secret_crash' not in r_sq_fail.text

    ask_sq_ok = [x for x in logs_sq.find_by_request_id(rid_sq_ok) if x.get('event') == 'ask.trace'][0]
    assert ask_sq_ok['persistence'] == 'persisted' and ask_sq_ok['backend'] == 'sqlite'
    ask_sq_fail = [x for x in logs_sq.find_by_request_id(b_sq_fail['request_id']) if x.get('event') == 'ask.trace'][0]
    assert ask_sq_fail['persistence'] == 'failed_persisted' and ask_sq_fail['backend'] == 'sqlite'

    monkeypatch.undo()
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setenv('MAX_CONCURRENT_QUERIES', '1')

    # Fake PG state: 200, 409 SessionBusy, 503 get_session down, 503 finish unknown
    pg_ok = _FakePgState()
    client_pg = TestClient(create_app(tmp_path / 'pg1', storage='local', warehouse=wh, application_state=pg_ok))
    with _LogCapture() as logs_pg:
        r_pg_ok = client_pg.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'})
        assert r_pg_ok.status_code == 200
        pg_ok.busy = True
        r_409 = client_pg.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'})
        assert r_409.status_code == 409
        assert r_409.json()['error_code'] == 'SESSION_BUSY'

        pg_ok.busy = False
        pg_ok.fail_finish = True
        r_503_unk = client_pg.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'})
        assert r_503_unk.status_code == 503
        assert r_503_unk.json()['error_code'] == 'PERSISTENCE_UNKNOWN'
        assert r_503_unk.json()['detail'] == '请求结果的持久化状态未知'
        rid_unk = r_503_unk.headers['X-Request-ID']

        pg_ok.fail_get_session = True
        r_503_down = client_pg.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'})
        assert r_503_down.status_code == 503
        assert r_503_down.json()['error_code'] == 'STATE_STORE_UNAVAILABLE'

    unk_log = [x for x in logs_pg.find_by_request_id(rid_unk) if x.get('event') == 'ask.trace'][0]
    assert unk_log['persistence'] == 'unknown' and unk_log['backend'] == 'postgres'

    # 429 capacity exhausted
    entered = threading.Event()
    release = threading.Event()

    def slow_ask(*_a, **_kw):
        entered.set()
        release.wait(timeout=3)
        return {'behavior': 'answer', 'answer': 'ok', 'metric': 'dau'}

    monkeypatch.setattr('agent.api.ask', slow_ask)
    app_cap = create_app(tmp_path / 'cap', storage='local', warehouse=wh)
    c_cap = TestClient(app_cap)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(lambda: c_cap.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'}))
        assert entered.wait(timeout=2)
        r_429 = c_cap.post('/ask', headers=headers, json={'question': '最近7天DAU是多少'})
        release.set()
        r_200 = f1.result(timeout=3)
    assert r_200.status_code == 200
    assert r_429.status_code == 429
    assert r_429.json()['error_code'] == 'CAPACITY_EXHAUSTED'


def test_task2_ops_metrics_fault_injection_and_alert_firing_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.delenv('DRAMA_AUTH_CONFIG', raising=False)
    obs.REGISTRY.reset()
    wh = _make_warehouse(tmp_path)
    pg_state = _FakePgState()
    app = create_app(tmp_path, storage='local', warehouse=wh, application_state=pg_state)
    client = TestClient(app, client=('127.0.0.1', 50000))
    headers_admin = {'Authorization': 'Bearer demo-admin'}
    headers_content = {'Authorization': 'Bearer demo-content'}

    # Original /metrics remains protected and returns role-scoped catalog
    assert client.get('/metrics').status_code == 401
    r_cat = client.get('/metrics', headers=headers_content)
    assert r_cat.status_code == 200
    assert isinstance(r_cat.json(), list)
    assert 'gross_pay' not in {item['name'] for item in r_cat.json()}

    # /ops/metrics restricts to loopback hosts by default; reject non-loopback
    assert TestClient(app, client=('192.0.2.10', 50000)).get('/ops/metrics').status_code == 403

    # Controlled latency + 503 state write failure + LLM timeout stub
    for _ in range(8):
        assert client.post('/ask', headers=headers_admin, json={'question': '最近7天DAU是多少'}).status_code == 200

    pg_state.fail_finish = True
    for _ in range(3):
        assert client.post('/ask', headers=headers_admin, json={'question': '最近7天DAU是多少'}).status_code == 503
    pg_state.fail_finish = False

    # Model stub raising TimeoutError via CompatibleLLM._send_once
    monkeypatch.setenv('LLM_API_KEY', 'dummy-test-key')
    monkeypatch.setenv('LLM_MODEL', 'dummy-test-model')
    monkeypatch.setenv('LLM_BASE_URL', 'https://example.invalid/v1')
    monkeypatch.setenv('LLM_TIMEOUT_SECONDS', '1')
    llm = CompatibleLLM()
    monkeypatch.setattr('urllib.request.urlopen', lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError('timed out')))
    monkeypatch.setenv('LLM_EVIDENCE_DIR', str(tmp_path / 'llm_ev'))
    with pytest.raises(RuntimeError):
        llm._send_once('ping')

    ops_resp = client.get('/ops/metrics')
    assert ops_resp.status_code == 200
    assert 'text/plain' in ops_resp.headers['content-type']
    text = ops_resp.text
    # No high-cardinality / sensitive labels
    assert 'demo-admin' not in text
    assert 'trace_id=' not in text
    assert 'request_id=' not in text
    samples = obs.parse_prometheus(text)
    assert samples[('dramadata_http_requests_total', frozenset({('route', '/ask'), ('method', 'POST'), ('status', '200')}))] == 8.0
    assert samples[('dramadata_http_requests_total', frozenset({('route', '/ask'), ('method', 'POST'), ('status', '503')}))] == 3.0
    assert samples[('dramadata_state_writes_total', frozenset({('backend', 'postgres'), ('operation', 'finish'), ('outcome', 'error')}))] == 3.0
    assert samples[('dramadata_llm_calls_total', frozenset({('outcome', 'timeout')}))] == 1.0

    # Local webhook receiver to verify firing, duplicate suppression, and recovery notification
    received = []

    class _Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length).decode('utf-8'))
            received.append(body)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'ok')

        def log_message(self, *_args):
            return None

    server = ThreadingHTTPServer(('127.0.0.1', 0), _Hook)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        clock = [1000.0]
        rules = (
            AlertRule(name='ask_503_ratio_high', metric_kind='ask_503_ratio', threshold=0.05, window_s=300, min_samples=10, for_s=0, cooldown_s=300, severity='critical'),
            AlertRule(name='ask_p95_latency_high', metric_kind='ask_p95_seconds', threshold=0.0, window_s=300, min_samples=10, for_s=0, cooldown_s=300, severity='warning'),
        )
        evaluator = AlertEvaluator(
            rules=rules,
            root=tmp_path / 'alerts',
            webhook=f'http://127.0.0.1:{server.server_port}/hook',
            now_fn=lambda: clock[0],
        )
        # Evaluation 1: 3/11 = 0.2727 >= 0.05 -> fires once; ask_p95 >= 0.0 also fires once
        r1 = evaluator.evaluate_text(client.get('/ops/metrics').text)
        assert r1['statuses']['ask_503_ratio_high']['status'] == 'firing'
        assert r1['statuses']['ask_p95_latency_high']['value'] > 0
        firing_count = len(received)
        assert firing_count == 2
        assert '[FIRING]' in received[0]['content']['text']

        # Evaluation 2 (30s later, still firing, within cooldown_s=300): suppressed
        clock[0] = 1030.0
        r2 = evaluator.evaluate_text(client.get('/ops/metrics').text)
        assert r2['statuses']['ask_503_ratio_high']['status'] == 'firing'
        assert len(received) == firing_count

        # Recovery: add 60 successful /ask calls (total 71, 503 ratio 3/71 = 0.0422 < 0.05) -> resolved notification once
        for _ in range(60):
            assert client.post('/ask', headers=headers_admin, json={'question': '最近7天DAU是多少'}).status_code == 200
        clock[0] = 1060.0
        r3 = evaluator.evaluate_text(client.get('/ops/metrics').text)
        assert r3['statuses']['ask_503_ratio_high']['status'] == 'resolved'
        assert len(received) == firing_count + 1
        assert '[RESOLVED]' in received[-1]['content']['text']
    finally:
        server.shutdown()
        server.server_close()


def test_task3_identity_source_hot_reload_and_revocation(tmp_path, monkeypatch):
    cfg = tmp_path / 'auth.json'
    _write_auth_config(cfg, [('tok-temp', 'temp-user', 'finance'), ('tok-keep', 'keep-user', 'admin')])
    monkeypatch.setenv('DRAMA_AUTH_CONFIG', str(cfg))
    wh = _make_warehouse(tmp_path)
    app = create_app(tmp_path, storage='local', warehouse=wh)
    client = TestClient(app)

    # Initially finance can see gross_pay
    r1 = client.get('/metrics', headers={'Authorization': 'Bearer tok-temp'})
    assert r1.status_code == 200
    assert 'gross_pay' in {m['name'] for m in r1.json()}

    # Downgrade to content without restart
    time.sleep(0.02)
    _write_auth_config(cfg, [('tok-temp', 'temp-user', 'content'), ('tok-keep', 'keep-user', 'admin')])
    r2 = client.get('/metrics', headers={'Authorization': 'Bearer tok-temp'})
    assert r2.status_code == 200
    assert 'gross_pay' not in {m['name'] for m in r2.json()}

    # Revoke tok-temp without restart -> 401; tok-keep still works
    time.sleep(0.02)
    _write_auth_config(cfg, [('tok-keep', 'keep-user', 'admin')])
    assert client.get('/metrics', headers={'Authorization': 'Bearer tok-temp'}).status_code == 401
    assert client.get('/metrics', headers={'Authorization': 'Bearer tok-keep'}).status_code == 200


def test_task2_alert_poller_graceful_stop_and_resilience(tmp_path):
    calls = []
    stop = threading.Event()

    def _fake_fetch(_url, timeout=3.0):
        calls.append(timeout)
        if len(calls) == 1:
            raise OSError('transient scrape error')
        if len(calls) >= 3:
            stop.set()
        return (
            '# TYPE dramadata_http_requests_total counter\n'
            'dramadata_http_requests_total{route="/ask",method="POST",status="200"} 10\n'
        )

    res = run_poller(
        url='http://127.0.0.1:0/ops/metrics',
        interval_s=0.01,
        rules=(AlertRule('ask_503_ratio_high', 'ask_503_ratio', 0.05, 300, 10, 0, 300, 'critical'),),
        root=tmp_path / 'poller_alerts',
        stop_event=stop,
        fetch_fn=_fake_fetch,
    )
    assert res['ticks'] == 3
    assert res['errors'] == 1
    assert len(res['history']) == 2
    assert res['history'][-1]['statuses']['ask_503_ratio_high']['denominator'] == 10.0
    assert res['history'][-1]['statuses']['ask_503_ratio_high']['numerator'] == 0.0
