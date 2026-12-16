"""Offline E2E suite for deterministic /ask routing, workflow, RAG, HITL, and rerank."""
from __future__ import annotations

import json
import socket
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.api import create_app
from agent.auth import Principal
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.ingestion import canonical, generate_corpus, sha
from agent.knowledge.service import KnowledgeService
from agent.knowledge.store import IndexStore
from agent.workflows import default_registry
from warehouse.engine import Warehouse

ROOT = Path(__file__).resolve().parents[1]


class CountingFakeEmbedding(FakeEmbedding):
    """FakeEmbedding that counts actual query embedding calls."""

    def __init__(self):
        self.encode_calls = 0
        self.query_encode_calls = 0

    def encode(self, texts, *, query=False, timeout=None):
        self.encode_calls += 1
        if query:
            self.query_encode_calls += 1
        return super().encode(texts, query=query, timeout=timeout)


class RecordingReranker:
    """Deterministic local fake reranker for offline tests."""

    def __init__(self, fn):
        self.fn = fn
        self.calls = 0
        self.seen_payloads = []

    def rerank(self, query, candidates):
        self.calls += 1
        self.seen_payloads.append(candidates)
        return self.fn(query, candidates)


def _auth_header(role: str = 'content') -> dict[str, str]:
    return {'Authorization': f'Bearer demo-{role}'}


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().casefold()
    return normalized in {'127.0.0.1', '::1', 'localhost'} or normalized.startswith('127.')


@pytest.fixture(autouse=True)
def offline_env_and_network_guard(monkeypatch):
    """Enforce strictly offline env flags and intercept any non-loopback socket connections."""
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setenv('LLM_ALLOW_LIVE', '0')
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_PAID', '0')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_GEMINI', '0')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_SILICONFLOW', '0')
    monkeypatch.delenv('AGENT_ROUTING_ENABLED', raising=False)
    monkeypatch.delenv('KNOWLEDGE_RERANK_ENABLED', raising=False)

    external_attempts: list[tuple[str, str]] = []
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection

    def _guard_addr(sock, address, kind: str):
        unix_family = getattr(socket, 'AF_UNIX', None)
        if unix_family is not None and sock.family == unix_family:
            return
        if isinstance(address, tuple) and address:
            host = address[0]
            if _is_loopback_host(host):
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
    base = tmp_path_factory.mktemp('offline_loop_assets')
    warehouse_root = base / 'warehouse'
    warehouse = Warehouse(warehouse_root, storage='local')
    warehouse.build(profile='smoke', batch_id='offline-smoke-v1')

    corpus_dir = base / 'corpus'
    generate_corpus(ROOT, corpus_dir, variants=1)
    manifest = json.loads((corpus_dir / 'manifest.json').read_bytes())
    for name, start, end in [
        ('effective-window-active', '2026-01-01', None),
        ('effective-window-expired', '2025-01-01', '2025-12-31'),
    ]:
        doc = {
            'doc_id': name,
            'version': 1,
            'status': 'current',
            'roles': ['admin', 'content'],
            'metric': None,
            'facts': {},
            'text': f'synthetic_effective_marker_{name}',
            'source_type': 'supplemental',
            'valid_from': start,
            'valid_to': end,
        }
        raw = canonical(doc)
        (corpus_dir / f'{name}.json').write_bytes(raw)
        manifest['files'][f'{name}.json'] = sha(raw)
    (corpus_dir / 'manifest.json').write_bytes(canonical(manifest))

    embedder = CountingFakeEmbedding()
    store = IndexStore(base / 'knowledge_index', ROOT, embedder, corpus_dir)
    index_id = store.build()
    service = KnowledgeService(store, clock=lambda: '2026-01-05')
    try:
        yield {
            'warehouse_dir': warehouse_root,
            'snapshot': warehouse.status(),
            'embedder': embedder,
            'store': store,
            'index_id': index_id,
            'service': service,
        }
    finally:
        service.close()


def _make_routed_client(tmp_path, shared_assets, *, routing_enabled=True, custom_retriever=None):
    """Create an isolated TestClient with its own temporary DuckDB snapshot, service.sqlite, and call counters."""
    app_root = tmp_path / 'app_state'
    app_root.mkdir(parents=True, exist_ok=True)
    wh = Warehouse(app_root, storage='local')
    wh.build(profile='smoke', batch_id='offline-smoke-v1')

    counts = {
        'workflow': 0,
        'warehouse_query': 0,
        'rag': 0,
        'embedding_query': 0,
        'hitl': 0,
    }

    base_registry = default_registry()

    class CountingRegistry:
        def is_registered(self, metric):
            return base_registry.is_registered(metric)

        def get(self, metric):
            return base_registry.get(metric)

        def execute(self, metric, principal, warehouse, **kwargs):
            counts['workflow'] += 1
            return base_registry.execute(metric, principal, warehouse, **kwargs)

    def counting_retriever(query, principal, k=5):
        counts['rag'] += 1
        before_q = shared_assets['embedder'].query_encode_calls
        try:
            fn = custom_retriever or shared_assets['service'].retrieve
            return fn(query, principal, k)
        finally:
            counts['embedding_query'] += shared_assets['embedder'].query_encode_calls - before_q

    app = create_app(
        root=app_root,
        storage='local',
        routing_enabled=routing_enabled,
        knowledge_retriever=counting_retriever,
        workflow_registry=CountingRegistry(),
    )

    orig_query = app.state.warehouse.query

    def counting_query(*args, **kwargs):
        counts['warehouse_query'] += 1
        return orig_query(*args, **kwargs)

    app.state.warehouse.query = counting_query

    orig_hitl_create = app.state.hitl_store.create_or_get

    def counting_hitl(*args, **kwargs):
        counts['hitl'] += 1
        return orig_hitl_create(*args, **kwargs)

    app.state.hitl_store.create_or_get = counting_hitl

    def reset_counts():
        for key in counts:
            counts[key] = 0

    return app, counts, reset_counts


def test_network_guard_blocks_external_connection(offline_env_and_network_guard):
    with pytest.raises(RuntimeError, match='Outbound network blocked'):
        socket.create_connection(('93.184.216.34', 443), timeout=0.1)
    assert len(offline_env_and_network_guard) == 1
    offline_env_and_network_guard.clear()


def test_routing_toggle_default_off_preserves_legacy_behavior(tmp_path, shared_offline_assets):
    app, counts, _ = _make_routed_client(tmp_path, shared_offline_assets, routing_enabled=None)
    with TestClient(app) as client:
        # Unauthenticated still 401; body role still rejected with 422.
        assert client.post('/ask', json={'question': '2026-01-01 日活'}).status_code == 401
        assert client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活', 'role': 'admin'}).status_code == 422

        # Direct SQL blocked.
        sql_res = client.post('/ask', headers=_auth_header('admin'), json={'question': 'SELECT COUNT(*) FROM dwd_activity'}).json()
        assert sql_res['behavior'] == 'refuse'

        # Legacy route handles DAU via legacy ask engine without calling new WorkflowRegistry or HITL.
        res = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'}).json()
        assert res['behavior'] == 'answer'
        assert 'route' not in res
        assert counts['workflow'] == 0
        assert counts['warehouse_query'] == 1
        assert counts['rag'] == 0
        assert counts['hitl'] == 0


def test_pure_workflow_dau_by_date_and_dimensions_zero_rag(tmp_path, shared_offline_assets):
    app, counts, reset = _make_routed_client(tmp_path, shared_offline_assets, routing_enabled=True)
    with TestClient(app) as client:
        for question, expected_dim in [
            ('查询 2026-01-01 到 2026-01-03 日活', None),
            ('查询 2026-01-01 到 2026-01-03 按天 日活', 'dt'),
            ('查询 2026-01-01 到 2026-01-03 按渠道 日活', 'install_channel'),
            ('查询 2026-01-01 到 2026-01-03 按计划 日活', 'install_campaign'),
        ]:
            reset()
            resp = client.post('/ask', headers=_auth_header('content'), json={'question': question})
            assert resp.status_code == 200
            body = resp.json()
            assert body['behavior'] == 'answer', body
            assert body['route'] == 'workflow'
            assert body['workflow_status'] == 'ok'
            assert body['metric'] == 'dau'
            assert body['plan']['dimension'] == expected_dim
            assert body['snapshot']['version'] == app.state.warehouse.status()['version']
            assert body['published_batch'] == app.state.warehouse.status()['batch_id']
            assert len(body['rows']) >= 1
            assert body['sql'] and 'SELECT' in body['sql']
            assert counts == {
                'workflow': 1,
                'warehouse_query': 1,
                'rag': 0,
                'embedding_query': 0,
                'hitl': 0,
            }


def test_workflow_distinguishes_empty_invalid_params_and_execution_error(tmp_path, shared_offline_assets, monkeypatch):
    app, counts, reset = _make_routed_client(tmp_path, shared_offline_assets, routing_enabled=True)
    with TestClient(app) as client:
        # 1. Valid params with no rows -> status == 'empty' (distinguished from error/invalid_params).
        reset()
        empty_body = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '查询 2025-01-01 按渠道 日活'},
        ).json()
        assert empty_body['behavior'] == 'answer'
        assert empty_body['route'] == 'workflow'
        assert empty_body['workflow_status'] == 'empty'
        assert empty_body['rows'] == []
        assert empty_body['snapshot']['version'] == app.state.warehouse.status()['version']
        assert counts == {'workflow': 1, 'warehouse_query': 1, 'rag': 0, 'embedding_query': 0, 'hitl': 0}

        # 2. Invalid params (unsupported dimension and out-of-range future date) -> clarify, 0 warehouse queries.
        for bad_q, expected_cat in [
            ('查询 2026-01-01 按国家 日活', 'unsupported_dimension'),
            ('查询 2099-01-01 日活', 'invalid_date_window'),
        ]:
            reset()
            bad_body = client.post('/ask', headers=_auth_header('content'), json={'question': bad_q}).json()
            assert bad_body['behavior'] == 'clarify'
            assert bad_body['workflow_status'] == 'invalid_params'
            assert bad_body['error_category'] == expected_cat
            assert counts == {'workflow': 0, 'warehouse_query': 0, 'rag': 0, 'embedding_query': 0, 'hitl': 0}

        # 3. Execution failure -> behavior == 'error', workflow_status == 'execution_error', zero secret/detail leak.
        reset()

        def failing_query(*args, **kwargs):
            counts['warehouse_query'] += 1
            raise RuntimeError('internal duck error secret-path-xyz')

        monkeypatch.setattr(app.state.warehouse, 'query', failing_query)
        err_body = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '查询 2026-01-01 日活'},
        ).json()
        assert err_body['behavior'] == 'error'
        assert err_body['route'] == 'workflow'
        assert err_body['workflow_status'] == 'execution_error'
        assert err_body['error_category'] == 'execution_error'
        assert err_body['snapshot']['version'] == app.state.warehouse.status()['version']
        assert 'secret-path-xyz' not in json.dumps(err_body, ensure_ascii=False)
        assert counts == {'workflow': 1, 'warehouse_query': 1, 'rag': 0, 'embedding_query': 0, 'hitl': 0}


def test_pure_rag_via_ask_zero_warehouse_query(tmp_path, shared_offline_assets):
    app, counts, reset = _make_routed_client(tmp_path, shared_offline_assets, routing_enabled=True)
    with TestClient(app) as client:
        for question in ['日活怎么算', '日活的口径是什么']:
            reset()
            resp = client.post('/ask', headers=_auth_header('content'), json={'question': question})
            assert resp.status_code == 200
            body = resp.json()
            assert body['behavior'] == 'answer', body
            assert body['route'] == 'rag'
            assert body['metric'] == 'dau'
            assert body['sql'] is None
            assert body['rows'] == []
            assert body['knowledge_index_id'] == shared_offline_assets['index_id']
            assert len(body['citations']) >= 1
            assert body['citations'][0]['path'] == 'metrics/m1.yaml'
            assert body['citations'][0]['index_id'] == shared_offline_assets['index_id']
            assert counts['workflow'] == 0
            assert counts['warehouse_query'] == 0
            assert counts['rag'] == 1
            assert counts['embedding_query'] >= 1
            assert counts['hitl'] == 0

    # Verify role prefilter + effective date enforcement directly on the temp KnowledgeService.
    svc = shared_offline_assets['service']
    content_principal = Principal('u-content', 'content')
    eff_res = svc.retrieve('synthetic_effective_marker_effective-window-expired synthetic_effective_marker_effective-window-active', content_principal, 10)
    doc_ids = {c['doc_id'] for c in eff_res['chunks']}
    assert 'effective-window-active' in doc_ids
    assert 'effective-window-expired' not in doc_ids
    hidden_res = svc.retrieve('arppu 付费', content_principal, 10)
    assert all(c['metric'] != 'arppu' for c in hidden_res['chunks'])


def test_combined_merges_numeric_and_definition_and_handles_partial_failure(tmp_path, shared_offline_assets, monkeypatch):
    # Happy path: Workflow + RAG merged by metric_id.
    app, counts, reset = _make_routed_client(tmp_path, shared_offline_assets, routing_enabled=True)
    with TestClient(app) as client:
        reset()
        body = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '查询 2026-01-01 到 2026-01-03 按渠道 的日活数值和口径定义'},
        ).json()
        assert body['behavior'] == 'answer', body
        assert body['route'] == 'combined'
        assert body['partial'] is False
        assert body['partial_failures'] == []
        assert body['metric'] == 'dau'
        assert body['workflow_status'] == 'ok'
        assert body['rag_status'] == 'ok'
        assert len(body['rows']) >= 1
        assert body['definition']
        assert len(body['citations']) >= 1
        assert body['knowledge_index_id'] == shared_offline_assets['index_id']
        assert body['snapshot']['version'] == app.state.warehouse.status()['version']
        assert body['published_batch'] == app.state.warehouse.status()['batch_id']
        assert counts['workflow'] == 1
        assert counts['warehouse_query'] == 1
        assert counts['rag'] == 1
        assert counts['embedding_query'] >= 1
        assert counts['hitl'] == 0

        # Partial failure A: Workflow fails, RAG succeeds.
        reset()

        def failing_query(*args, **kwargs):
            counts['warehouse_query'] += 1
            raise RuntimeError('transient duckdb error')

        monkeypatch.setattr(app.state.warehouse, 'query', failing_query)
        wf_fail_body = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '2026-01-01 日活数值和口径'},
        ).json()
        assert wf_fail_body['behavior'] == 'answer'
        assert wf_fail_body['route'] == 'combined'
        assert wf_fail_body['partial'] is True
        assert wf_fail_body['partial_failures'] == ['workflow']
        assert wf_fail_body['workflow_status'] == 'execution_error'
        assert wf_fail_body['rag_status'] == 'ok'
        assert wf_fail_body['rows'] == []
        assert wf_fail_body['definition']
        assert len(wf_fail_body['citations']) >= 1
        assert wf_fail_body['knowledge_index_id'] == shared_offline_assets['index_id']
        assert counts['workflow'] == 1 and counts['rag'] == 1

    # Partial failure B: RAG unavailable, Workflow succeeds.
    def unavailable_rag(query, principal, k=5):
        return {
            'status': 'unavailable',
            'chunks': [],
            'index_id': shared_offline_assets['index_id'],
            'degraded': ['source_identity_mismatch'],
            'rerank': {'enabled': False, 'applied': False, 'candidate_count': 0, 'fallback_reason': None},
        }

    app2, counts2, reset2 = _make_routed_client(
        tmp_path / 'rag_fail',
        shared_offline_assets,
        routing_enabled=True,
        custom_retriever=unavailable_rag,
    )
    with TestClient(app2) as client2:
        reset2()
        rag_fail_body = client2.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '2026-01-01 日活数值和口径'},
        ).json()
        assert rag_fail_body['behavior'] == 'answer'
        assert rag_fail_body['route'] == 'combined'
        assert rag_fail_body['partial'] is True
        assert rag_fail_body['partial_failures'] == ['rag']
        assert rag_fail_body['workflow_status'] == 'ok'
        assert rag_fail_body['rag_status'] == 'failed'
        assert len(rag_fail_body['rows']) == 1
        assert rag_fail_body['snapshot']['version'] == app2.state.warehouse.status()['version']
        assert rag_fail_body['citations'] == []
        assert counts2['workflow'] == 1
        assert counts2['warehouse_query'] == 1
        assert counts2['rag'] == 1


def test_clarify_and_refuse_zero_queries_and_zero_hitl_writes(tmp_path, shared_offline_assets):
    app, counts, reset = _make_routed_client(tmp_path, shared_offline_assets, routing_enabled=True)
    with TestClient(app) as client:
        for clarify_q in ['查一下日活', '查一下 2026-01-01 的数据']:
            reset()
            body = client.post('/ask', headers=_auth_header('content'), json={'question': clarify_q}).json()
            assert body['behavior'] == 'clarify'
            assert body['route'] == 'clarify'
            assert counts == {'workflow': 0, 'warehouse_query': 0, 'rag': 0, 'embedding_query': 0, 'hitl': 0}

        for role, refuse_q in [
            ('content', '2026-01-01 arppu 数值和口径'),
            ('content', 'arppu怎么算'),
            ('content', '2026-01-01 广告花费'),
            ('admin', 'SELECT COUNT(*) FROM dwd_activity'),
        ]:
            reset()
            body = client.post('/ask', headers=_auth_header(role), json={'question': refuse_q}).json()
            assert body['behavior'] == 'refuse', (role, refuse_q, body)
            assert body['route'] == 'refuse'
            assert counts == {'workflow': 0, 'warehouse_query': 0, 'rag': 0, 'embedding_query': 0, 'hitl': 0}

        assert app.state.hitl_store.count_cases() == 0


def test_hitl_explicit_idempotency_concurrency_isolation_and_sanitization(tmp_path, shared_offline_assets):
    app, counts, reset = _make_routed_client(tmp_path, shared_offline_assets, routing_enabled=True)
    secret_marker = 'secret-token-xyz-999'
    with TestClient(app) as client:
        # 1. Explicit handoff + sequential duplicate idempotency.
        reset()
        first = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-hitl-seq'},
            json={'question': f'请转人工处理 日活异常 {secret_marker}'},
        )
        assert first.status_code == 200
        first_body = first.json()
        assert first_body['behavior'] == 'hitl'
        assert first_body['route'] == 'hitl'
        assert first_body['case_status'] == 'pending'
        assert first_body['status'] == 'pending'
        assert first_body['deduplicated'] is False
        case_id = first_body['case_id']
        assert counts == {'workflow': 0, 'warehouse_query': 0, 'rag': 0, 'embedding_query': 0, 'hitl': 1}

        second_body = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'idem-hitl-seq'},
            json={'question': f'请转人工处理 日活异常 {secret_marker}'},
        ).json()
        assert second_body['case_id'] == case_id
        assert second_body['case_status'] == 'pending'
        assert second_body['deduplicated'] is True

        # Same idempotency key for a different user creates an independent isolated case.
        other_user_body = client.post(
            '/ask',
            headers={**_auth_header('ads'), 'Idempotency-Key': 'idem-hitl-seq'},
            json={'question': '请转人工介入'},
        ).json()
        assert other_user_body['case_id'] != case_id
        assert other_user_body['deduplicated'] is False
        assert client.get(f"/hitl/{other_user_body['case_id']}", headers=_auth_header('content')).status_code == 403

        # 2. Owner-only read & cross-user isolation (403 even for admin/other roles).
        owner_read = client.get(f'/hitl/{case_id}', headers=_auth_header('content'))
        assert owner_read.status_code == 200
        assert owner_read.json()['status'] == 'pending'
        assert owner_read.json()['reason_code'] == 'explicit_user_handoff'

        assert client.get(f'/hitl/{case_id}', headers=_auth_header('ads')).status_code == 403
        assert client.get(f'/hitl/{case_id}', headers=_auth_header('admin')).status_code == 403
        assert client.get(f'/hitl/{case_id}').status_code == 401
        assert client.get('/hitl/hitl_nonexistent', headers=_auth_header('content')).status_code == 404

        # 3. Concurrent submissions with same user + same Idempotency-Key produce strictly 1 row.
        def submit_concurrent(_i):
            return client.post(
                '/ask',
                headers=_auth_header('content'),
                json={
                    'question': '请转人工介入',
                    'idempotency_key': 'idem-hitl-concurrent',
                },
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(submit_concurrent, range(6)))

        assert all(r.status_code == 200 for r in responses)
        concurrent_ids = {r.json()['case_id'] for r in responses}
        assert len(concurrent_ids) == 1
        assert app.state.hitl_store.count_cases() == 3

        # 4. Sanitization check directly on SQLite rows.
        con = sqlite3.connect(app.state.hitl_store.db_path)
        try:
            rows = con.execute('SELECT * FROM hitl_cases').fetchall()
            serialized = json.dumps(rows, ensure_ascii=False)
        finally:
            con.close()
        assert secret_marker not in serialized
        assert '请转人工处理' not in serialized


def test_authorized_evidence_conflict_escalates_to_hitl_on_rag_and_combined(tmp_path, shared_offline_assets):
    def conflicting_retriever(query, principal, k=5):
        real = shared_offline_assets['service'].retrieve(query, principal, k)
        auth_chunk = next(
            c for c in real['chunks']
            if c.get('metric') == 'dau' and c.get('source_type') == 'authoritative'
        )
        conflicting_chunk = json.loads(json.dumps(auth_chunk))
        conflicting_chunk['chunk_id'] = 'conflict-dau-chunk-v2'
        conflicting_chunk['paragraph'] = 'metrics/m1.yaml:alt:p1'
        conflicting_chunk['facts']['definition'] = '冲突候选口径：仅统计播放完成事件用户数'
        patched = dict(real)
        patched['chunks'] = [auth_chunk, conflicting_chunk] + [
            c for c in real['chunks'] if c['chunk_id'] != auth_chunk['chunk_id']
        ]
        return patched

    app, counts, reset = _make_routed_client(
        tmp_path,
        shared_offline_assets,
        routing_enabled=True,
        custom_retriever=conflicting_retriever,
    )
    with TestClient(app) as client:
        # Pure RAG conflict -> HITL pending.
        reset()
        rag_conflict = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'conflict-rag-1'},
            json={'question': '日活的口径是什么'},
        ).json()
        assert rag_conflict['behavior'] == 'hitl'
        assert rag_conflict['route'] == 'hitl'
        assert rag_conflict['case_status'] == 'pending'
        assert rag_conflict['reason_code'] == 'evidence_conflict'
        assert rag_conflict['conflict'] is True
        assert counts['workflow'] == 0
        assert counts['warehouse_query'] == 0
        assert counts['rag'] == 1
        assert counts['hitl'] == 1
        assert client.get(f"/hitl/{rag_conflict['case_id']}", headers=_auth_header('content')).status_code == 200
        assert client.get(f"/hitl/{rag_conflict['case_id']}", headers=_auth_header('finance')).status_code == 403

        # Combined conflict -> HITL pending.
        reset()
        comb_conflict = client.post(
            '/ask',
            headers={**_auth_header('content'), 'Idempotency-Key': 'conflict-comb-1'},
            json={'question': '查询 2026-01-01 日活数值和口径'},
        ).json()
        assert comb_conflict['behavior'] == 'hitl'
        assert comb_conflict['route'] == 'hitl'
        assert comb_conflict['case_status'] == 'pending'
        assert comb_conflict['reason_code'] == 'evidence_conflict'
        assert comb_conflict['conflict'] is True
        assert counts['workflow'] == 1
        assert counts['rag'] == 1
        assert counts['hitl'] == 1


def test_rerank_default_off_enabled_reorders_preserves_authority_and_degrades(tmp_path, shared_offline_assets, monkeypatch):
    # Build small isolated corpus with 1 authoritative + 3 supplemental chunks for 'dau' so rerank reordering is deterministic.
    corpus_dir = tmp_path / 'corpus'
    generate_corpus(ROOT, corpus_dir, variants=1)
    manifest = json.loads((corpus_dir / 'manifest.json').read_bytes())
    for idx, label in enumerate(['alpha', 'beta', 'gamma'], 1):
        doc = {
            'doc_id': f'sup-{label}',
            'version': 1,
            'status': 'current',
            'roles': ['admin', 'content'],
            'metric': None,
            'facts': {},
            'text': f'日活 rerank_probe_token_{label} supplemental candidate {idx}',
            'source_type': 'supplemental',
            'valid_from': '2026-01-01',
            'valid_to': None,
        }
        raw = canonical(doc)
        fname = f'sup-{label}.json'
        (corpus_dir / fname).write_bytes(raw)
        manifest['files'][fname] = sha(raw)
    (corpus_dir / 'manifest.json').write_bytes(canonical(manifest))

    store = IndexStore(tmp_path / 'idx', ROOT, CountingFakeEmbedding(), corpus_dir)
    store.build()
    principal = Principal('u-content', 'content')
    query = '日活 rerank_probe_token_alpha rerank_probe_token_beta rerank_probe_token_gamma'

    # 1. Default OFF: reranker never invoked, c['scores'] stays strictly within {'lexical','dense','rrf'}.
    off_reranker = RecordingReranker(lambda q, cands: [(c['chunk_id'], 1.0) for c in cands])
    with KnowledgeService(store, clock=lambda: '2026-01-05', reranker=off_reranker) as svc_off:
        res_off = svc_off.retrieve(query, principal, 10)
        assert res_off['status'] == 'ok'
        assert res_off['rerank'] == {'enabled': False, 'applied': False, 'candidate_count': 0, 'fallback_reason': None}
        assert off_reranker.calls == 0
        assert all(set(c['scores']) <= {'lexical', 'dense', 'rrf'} for c in res_off['chunks'])
        baseline_ids = [c['chunk_id'] for c in res_off['chunks']]
        sup_ids = [c['chunk_id'] for c in res_off['chunks'] if c['source_type'] == 'supplemental']
        assert len(sup_ids) >= 2

    # 2. Enabled ON: reorders supplemental candidates while keeping authoritative tier first even if supplemental gets 999.0.
    def invert_and_boost_supplemental(q, cands):
        out = []
        for rank, c in enumerate(cands):
            if c['source_type'] == 'supplemental':
                out.append({'chunk_id': c['chunk_id'], 'score': 900.0 + rank})
            else:
                out.append({'chunk_id': c['chunk_id'], 'score': 0.01})
        return out

    on_reranker = RecordingReranker(invert_and_boost_supplemental)
    with KnowledgeService(
        store,
        clock=lambda: '2026-01-05',
        reranker=on_reranker,
        rerank_enabled=True,
        rerank_max_candidates=3,
        rerank_timeout_seconds=0.5,
    ) as svc_on:
        res_on = svc_on.retrieve(query, principal, 10)
        assert res_on['status'] == 'ok'
        assert not res_on['degraded']
        assert res_on['rerank'] == {'enabled': True, 'applied': True, 'candidate_count': 3, 'fallback_reason': None}
        assert on_reranker.calls == 1
        assert len(on_reranker.seen_payloads[0]) == 3  # candidate count cap enforced
        assert all(c['chunk_id'] in baseline_ids for c in on_reranker.seen_payloads[0])
        assert res_on['chunks'][0]['source_type'] == 'authoritative'
        reordered_sup = [c['chunk_id'] for c in res_on['chunks'] if c['source_type'] == 'supplemental']
        assert reordered_sup != sup_ids

        # Also wire rerank-enabled KnowledgeService into /ask via env KNOWLEDGE_RERANK_ENABLED=1.
        monkeypatch.setenv('KNOWLEDGE_RERANK_ENABLED', '1')
        app, counts, _ = _make_routed_client(
            tmp_path / 'rerank_api',
            shared_offline_assets,
            routing_enabled=True,
            custom_retriever=svc_on.retrieve,
        )
        with TestClient(app) as client:
            api_rag = client.post('/ask', headers=_auth_header('content'), json={'question': '日活怎么算'}).json()
            assert api_rag['behavior'] == 'answer'
            assert api_rag['route'] == 'rag'
            assert api_rag['rerank']['applied'] is True
            assert len(api_rag['citations']) >= 1
            assert counts['workflow'] == 0 and counts['rag'] == 1

    # 3. Timeout fallback restores exact RRF order and records reason.
    def slow_rerank(q, cands):
        time.sleep(0.25)
        return [(c['chunk_id'], 1.0) for c in cands]

    with KnowledgeService(
        store,
        clock=lambda: '2026-01-05',
        reranker=slow_rerank,
        rerank_enabled=True,
        rerank_timeout_seconds=0.03,
    ) as svc_timeout:
        res_to = svc_timeout.retrieve(query, principal, 10)
        assert res_to['status'] == 'ok'
        assert [c['chunk_id'] for c in res_to['chunks']] == baseline_ids
        assert 'rerank_timeout' in res_to['degraded']
        assert res_to['rerank']['fallback_reason'] == 'rerank_timeout'

    # 4. Exception fallback restores exact RRF order and records reason.
    def broken_rerank(q, cands):
        raise RuntimeError('reranker crashed')

    with KnowledgeService(
        store,
        clock=lambda: '2026-01-05',
        reranker=broken_rerank,
        rerank_enabled=True,
    ) as svc_err:
        res_err = svc_err.retrieve(query, principal, 10)
        assert res_err['status'] == 'ok'
        assert [c['chunk_id'] for c in res_err['chunks']] == baseline_ids
        assert 'rerank_error' in res_err['degraded']
        assert res_err['rerank']['fallback_reason'] == 'rerank_error'

    # 5. Unknown / unauthorized candidate returned by reranker triggers fallback and preserves boundary.
    def unknown_candidate_rerank(q, cands):
        return [('unknown-unauthorized-chunk-id', 999.0)]

    with KnowledgeService(
        store,
        clock=lambda: '2026-01-05',
        reranker=unknown_candidate_rerank,
        rerank_enabled=True,
    ) as svc_unk:
        res_unk = svc_unk.retrieve(query, principal, 10)
        assert res_unk['status'] == 'ok'
        assert [c['chunk_id'] for c in res_unk['chunks']] == baseline_ids
        assert 'rerank_unknown_candidate' in res_unk['degraded']
        assert res_unk['rerank']['fallback_reason'] == 'rerank_unknown_candidate'
