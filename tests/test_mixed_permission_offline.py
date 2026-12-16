"""Offline E2E mixed-permission RBAC regression suite for /ask (routing OFF/ON, mock/live)."""
from __future__ import annotations

import json
import socket
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.api import create_app
from agent.auth import Principal, policy_version
import agent.engine as engine_mod
from agent.engine import ask
from agent.session_auth import (
    SESSION_CONTEXT_FORBIDDEN_CODE,
    SESSION_CONTEXT_FORBIDDEN_MESSAGE,
    SessionContextForbiddenError,
)
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.ingestion import generate_corpus
from agent.knowledge.service import KnowledgeService
from agent.knowledge.store import IndexStore
from agent.workflows import default_registry
from warehouse.engine import Warehouse

ROOT = Path(__file__).resolve().parents[1]

CONTENT_FORBIDDEN_MARKERS = (
    'ad_spend',
    'gross_pay',
    'arppu',
    '投流消耗',
    '付费总额',
    '付费人均收入',
    '投放计划日期消耗',
    '历史成功支付金额',
    '去重成功付费用户',
    'dwd_spend',
    'dwd_orders',
    'spend_cents',
    'amount_cents',
    'SELECT',
)

ADS_FORBIDDEN_MARKERS = (
    'retention_d1',
    '次日留存率',
    '安装 cohort',
    'dwd_activity',
    'SELECT',
)


class CountingFakeEmbedding(FakeEmbedding):
    """FakeEmbedding that counts query embedding calls."""

    def __init__(self):
        self.encode_calls = 0
        self.query_encode_calls = 0

    def encode(self, texts, *, query=False, timeout=None):
        self.encode_calls += 1
        if query:
            self.query_encode_calls += 1
        return super().encode(texts, query=query, timeout=timeout)


def _auth_header(role: str) -> dict[str, str]:
    return {'Authorization': f'Bearer demo-{role}'}


def _other_non_admin_role(role: str) -> str:
    return 'ads' if role != 'ads' else 'content'


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().casefold()
    return normalized in {'127.0.0.1', '::1', 'localhost'} or normalized.startswith('127.')


@pytest.fixture(autouse=True)
def offline_env_and_network_guard(monkeypatch):
    """Enforce strictly offline env flags and block non-loopback sockets."""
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
        if isinstance(address, tuple) and address and _is_loopback_host(address[0]):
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
    """Build one temporary synthetic KnowledgeService with FakeEmbedding."""
    base = tmp_path_factory.mktemp('mixed_perm_assets')
    corpus_dir = base / 'corpus'
    generate_corpus(ROOT, corpus_dir, variants=1)
    embedder = CountingFakeEmbedding()
    store = IndexStore(base / 'knowledge_index', ROOT, embedder, corpus_dir)
    index_id = store.build()
    service = KnowledgeService(store, clock=lambda: '2026-01-05')
    try:
        yield {
            'embedder': embedder,
            'store': store,
            'index_id': index_id,
            'service': service,
        }
    finally:
        service.close()


def _make_client_env(tmp_path, shared_assets, monkeypatch, *, routing_enabled: bool):
    """Create isolated /ask FastAPI app with local DuckDB smoke warehouse and call spies."""
    app_root = tmp_path / 'app_state'
    app_root.mkdir(parents=True, exist_ok=True)
    wh = Warehouse(app_root, storage='local')
    wh.build(profile='smoke', batch_id='mixed-perm-smoke-v1')

    monkeypatch.setenv('AGENT_ROUTING_ENABLED', '1' if routing_enabled else '0')

    counts = {
        'workflow': 0,
        'warehouse_query': 0,
        'engine_retrieve': 0,
        'knowledge_retriever': 0,
        'knowledge_pkg_retrieve': 0,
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

    def counting_knowledge_retriever(query, principal, k=5):
        counts['knowledge_retriever'] += 1
        before_q = shared_assets['embedder'].query_encode_calls
        try:
            return shared_assets['service'].retrieve(query, principal, k)
        finally:
            counts['embedding_query'] += shared_assets['embedder'].query_encode_calls - before_q

    import agent.engine as engine_mod
    orig_engine_retrieve = engine_mod.retrieve

    def counting_engine_retrieve(*args, **kwargs):
        counts['engine_retrieve'] += 1
        return orig_engine_retrieve(*args, **kwargs)

    monkeypatch.setattr(engine_mod, 'retrieve', counting_engine_retrieve)

    import agent.knowledge as knowledge_pkg

    def counting_knowledge_pkg_retrieve(query, principal, k=5):
        counts['knowledge_pkg_retrieve'] += 1
        before_q = shared_assets['embedder'].query_encode_calls
        try:
            return shared_assets['service'].retrieve(query, principal, k)
        finally:
            counts['embedding_query'] += shared_assets['embedder'].query_encode_calls - before_q

    monkeypatch.setattr(knowledge_pkg, 'retrieve', counting_knowledge_pkg_retrieve)

    app = create_app(
        root=app_root,
        storage='local',
        routing_enabled=routing_enabled,
        knowledge_retriever=counting_knowledge_retriever,
        workflow_registry=CountingRegistry(),
    )

    orig_wh_query = app.state.warehouse.query

    def counting_wh_query(*args, **kwargs):
        counts['warehouse_query'] += 1
        return orig_wh_query(*args, **kwargs)

    app.state.warehouse.query = counting_wh_query

    orig_hitl_create = app.state.hitl_store.create_or_get

    def counting_hitl_create(*args, **kwargs):
        counts['hitl'] += 1
        return orig_hitl_create(*args, **kwargs)

    app.state.hitl_store.create_or_get = counting_hitl_create

    def reset_counts():
        for k in counts:
            counts[k] = 0

    return app, app_root, counts, reset_counts


def _assert_no_leakage(text: str, forbidden_markers: tuple[str, ...]) -> None:
    for marker in forbidden_markers:
        assert marker not in text, f'Unexpected unauthorized marker {marker!r} in payload: {text}'


def _read_session_plan(app_root: Path, session_id: str) -> dict:
    with sqlite3.connect(app_root / 'service.sqlite') as con:
        row = con.execute('SELECT plan FROM sessions WHERE id = ?', (session_id,)).fetchone()
    assert row is not None
    return json.loads(row[0])


def test_legacy_mock_mixed_permissions_refused_with_zero_side_effects(tmp_path, shared_offline_assets, monkeypatch):
    app, app_root, counts, reset = _make_client_env(tmp_path, shared_offline_assets, monkeypatch, routing_enabled=False)
    mixed_cases = [
        # Discrepancy 1 & 2
        ('content', '2026-01-01 日活跃用户和消耗', CONTENT_FORBIDDEN_MARKERS),
        ('content', '2026-01-01 日活跃用户与付费总额', CONTENT_FORBIDDEN_MARKERS),
        # Reversed order
        ('content', '2026-01-01 消耗和日活跃用户', CONTENT_FORBIDDEN_MARKERS),
        ('content', '2026-01-01 arppu和日活', CONTENT_FORBIDDEN_MARKERS),
        # Aliases
        ('content', '2026-01-01 日活和投流消耗', CONTENT_FORBIDDEN_MARKERS),
        ('ads', '2026-01-01 广告花费与次留', ADS_FORBIDDEN_MARKERS),
        # Full-width
        ('content', '2026-01-01 ＤＡＵ和ＡＲＰＰＵ', CONTENT_FORBIDDEN_MARKERS),
        ('content', '2026-01-01 日活跃用户与ＧＲＯＳＳ_ＰＡＹ', CONTENT_FORBIDDEN_MARKERS),
        # Knowledge-intent mixed
        ('content', '日活和arppu怎么算', CONTENT_FORBIDDEN_MARKERS),
        # Explicit HITL mixed
        ('content', '请转人工处理 日活和arppu', CONTENT_FORBIDDEN_MARKERS),
        ('content', '请转人工处理 日活跃用户和消耗', CONTENT_FORBIDDEN_MARKERS),
    ]

    with TestClient(app) as client:
        for role, question, forbidden in mixed_cases:
            reset()
            resp = client.post('/ask', headers=_auth_header(role), json={'question': question})
            assert resp.status_code == 200, (role, question, resp.text)
            body = resp.json()
            assert body['behavior'] == 'refuse', (role, question, body)
            assert body['rows'] == [], (role, question, body)
            assert body['sql'] is None, (role, question, body)
            assert body['metric'] is None, (role, question, body)
            assert body['citations'] == [], (role, question, body)
            assert body['plan'] == {}, (role, question, body)
            assert counts == {
                'workflow': 0,
                'warehouse_query': 0,
                'engine_retrieve': 0,
                'knowledge_retriever': 0,
                'knowledge_pkg_retrieve': 0,
                'embedding_query': 0,
                'hitl': 0,
            }, (role, question, counts)
            assert app.state.hitl_store.count_cases() == 0
            _assert_no_leakage(resp.text, forbidden)

            trace_id = body['trace_id']
            own_trace = client.get(f'/trace/{trace_id}', headers=_auth_header(role))
            assert own_trace.status_code == 200
            _assert_no_leakage(own_trace.text, forbidden)
            other_trace = client.get(f'/trace/{trace_id}', headers=_auth_header(_other_non_admin_role(role)))
            assert other_trace.status_code == 403

        # Multi-turn: valid session plan is preserved after mixed refusal.
        reset()
        first = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'}).json()
        assert first['behavior'] == 'answer'
        assert first['metric'] == 'dau'
        sid = first['session_id']
        saved_plan = _read_session_plan(app_root, sid)
        assert saved_plan['metric'] == 'dau'

        for mixed_q in ['2026-01-01 日活跃用户和消耗', '2026-01-01 日活跃用户与付费总额']:
            reset()
            ref = client.post('/ask', headers=_auth_header('content'), json={'question': mixed_q, 'session_id': sid}).json()
            assert ref['behavior'] == 'refuse'
            assert counts['warehouse_query'] == 0 and counts['engine_retrieve'] == 0
            assert _read_session_plan(app_root, sid) == saved_plan

        followup = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': sid}).json()
        assert followup['behavior'] == 'answer', followup
        assert followup['metric'] == 'dau'
        assert followup['plan']['dimension'] == 'install_channel'


def test_legacy_live_mode_mixed_permissions_refused_with_zero_llm_calls(tmp_path, shared_offline_assets, monkeypatch):
    app, _, counts, reset = _make_client_env(tmp_path, shared_offline_assets, monkeypatch, routing_enabled=False)
    monkeypatch.setenv('LLM_MODE', 'live')

    llm_calls = 0

    class FailingStubLLM:
        def generate(self, prompt):
            nonlocal llm_calls
            llm_calls += 1
            raise AssertionError('Live LLM.generate must never be called for mixed unauthorized queries')

    def stub_provider(mode='live', **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError('Live LLM provider must never be called for mixed unauthorized queries')

    monkeypatch.setattr('agent.engine.provider', stub_provider)
    monkeypatch.setattr('agent.llm.provider', stub_provider)

    live_cases = [
        '2026-01-01 日活跃用户和消耗',
        '2026-01-01 日活跃用户与付费总额',
        '日活和arppu怎么算',
    ]

    with TestClient(app) as client:
        for question in live_cases:
            reset()
            llm_calls = 0
            resp = client.post('/ask', headers=_auth_header('content'), json={'question': question})
            assert resp.status_code == 200, (question, resp.text)
            body = resp.json()
            assert body['behavior'] == 'refuse', (question, body)
            assert body['rows'] == []
            assert body['sql'] is None
            assert body['metric'] is None
            assert llm_calls == 0
            assert counts == {
                'workflow': 0,
                'warehouse_query': 0,
                'engine_retrieve': 0,
                'knowledge_retriever': 0,
                'knowledge_pkg_retrieve': 0,
                'embedding_query': 0,
                'hitl': 0,
            }
            assert app.state.hitl_store.count_cases() == 0
            _assert_no_leakage(resp.text, CONTENT_FORBIDDEN_MARKERS)

            trace_id = body['trace_id']
            own_trace = client.get(f'/trace/{trace_id}', headers=_auth_header('content'))
            assert own_trace.status_code == 200
            _assert_no_leakage(own_trace.text, CONTENT_FORBIDDEN_MARKERS)
            assert client.get(f'/trace/{trace_id}', headers=_auth_header('ads')).status_code == 403


def test_routed_mock_mixed_permissions_refused_with_exact_trace_and_session_preservation(
    tmp_path, shared_offline_assets, monkeypatch
):
    app, app_root, counts, reset = _make_client_env(tmp_path, shared_offline_assets, monkeypatch, routing_enabled=True)
    routed_cases = [
        # Workflow
        ('content', '2026-01-01 日活跃用户和消耗', CONTENT_FORBIDDEN_MARKERS),
        ('content', '2026-01-01 日活跃用户与付费总额', CONTENT_FORBIDDEN_MARKERS),
        ('content', '2026-01-01 消耗和日活跃用户', CONTENT_FORBIDDEN_MARKERS),
        ('content', '2026-01-01 ＤＡＵ和ＡＲＰＰＵ', CONTENT_FORBIDDEN_MARKERS),
        ('ads', '2026-01-01 广告花费和次留', ADS_FORBIDDEN_MARKERS),
        # RAG
        ('content', '日活和arppu怎么算', CONTENT_FORBIDDEN_MARKERS),
        ('content', 'ＡＲＰＰＵ和ＤＡＵ口径是什么', CONTENT_FORBIDDEN_MARKERS),
        # Combined
        ('content', '2026-01-01 日活和arppu数值和口径', CONTENT_FORBIDDEN_MARKERS),
        # Explicit HITL
        ('content', '请转人工处理 日活和arppu', CONTENT_FORBIDDEN_MARKERS),
    ]

    with TestClient(app) as client:
        for role, question, forbidden in routed_cases:
            reset()
            resp = client.post('/ask', headers=_auth_header(role), json={'question': question})
            assert resp.status_code == 200, (role, question, resp.text)
            body = resp.json()
            assert body['behavior'] == 'refuse', (role, question, body)
            assert body['route'] == 'refuse', (role, question, body)
            assert body['error_category'] == 'metric_not_authorized', (role, question, body)
            assert body['citations'] == []
            assert body['rows'] == []
            assert body['sql'] is None
            assert body['metric'] is None
            assert body['plan'] == {}
            assert counts == {
                'workflow': 0,
                'warehouse_query': 0,
                'engine_retrieve': 0,
                'knowledge_retriever': 0,
                'knowledge_pkg_retrieve': 0,
                'embedding_query': 0,
                'hitl': 0,
            }
            assert app.state.hitl_store.count_cases() == 0
            _assert_no_leakage(resp.text, forbidden)

            trace_id = body['trace_id']
            own_trace = client.get(f'/trace/{trace_id}', headers=_auth_header(role))
            assert own_trace.status_code == 200
            _assert_no_leakage(own_trace.text, forbidden)
            trace_steps = own_trace.json()['trace']
            assert len(trace_steps) == 2, trace_steps
            assert trace_steps[0] == {'step': 'pre_routing_rbac', 'accepted': False}
            assert trace_steps[1]['step'] == 'complete'
            assert trace_steps[1]['route'] == 'refuse'
            assert client.get(f'/trace/{trace_id}', headers=_auth_header(_other_non_admin_role(role))).status_code == 403

        # Multi-turn: valid session plan preserved across mixed refusal under routing=1.
        reset()
        first = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'}).json()
        assert first['behavior'] == 'answer'
        assert first['route'] == 'workflow'
        assert first['metric'] == 'dau'
        sid = first['session_id']
        saved_plan = _read_session_plan(app_root, sid)
        assert saved_plan['metric'] == 'dau'

        for mixed_q in ['2026-01-01 日活跃用户和消耗', '2026-01-01 日活和arppu数值和口径']:
            reset()
            ref = client.post('/ask', headers=_auth_header('content'), json={'question': mixed_q, 'session_id': sid}).json()
            assert ref['behavior'] == 'refuse'
            assert ref['route'] == 'refuse'
            assert _read_session_plan(app_root, sid) == saved_plan

        followup = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': sid}).json()
        assert followup['behavior'] == 'answer', followup
        assert followup['route'] == 'workflow'
        assert followup['metric'] == 'dau'
        assert followup['plan']['dimension'] == 'install_channel'


@pytest.mark.parametrize('routing_enabled', [False, True])
def test_positive_regressions_single_authorized_rag_and_authorized_multi_metric(
    tmp_path, shared_offline_assets, monkeypatch, routing_enabled
):
    app, _, counts, reset = _make_client_env(
        tmp_path, shared_offline_assets, monkeypatch, routing_enabled=routing_enabled
    )

    with TestClient(app) as client:
        # 1. Single authorized metric queries.
        reset()
        dau_res = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'}).json()
        assert dau_res['behavior'] == 'answer', dau_res
        assert dau_res['metric'] == 'dau'
        assert len(dau_res['rows']) >= 1

        for role, question, expected_metric in [
            ('ads', '2026-01-01 广告花费', 'ad_spend'),
            ('admin', '2026-01-01 付费总额', 'gross_pay'),
            ('finance', '2026-01-01 arppu', 'arppu'),
        ]:
            reset()
            res = client.post('/ask', headers=_auth_header(role), json={'question': question}).json()
            if not routing_enabled:
                assert res['behavior'] == 'answer', (role, question, res)
                assert res['metric'] == expected_metric
                assert len(res['rows']) >= 1
            else:
                # In routed mode, default_registry only registers 'dau'; non-dau authorized metrics
                # must NOT be refused—they reach workflow registration check and clarify.
                assert res['behavior'] == 'clarify', (role, question, res)
                assert res['route'] == 'clarify'
                assert res['error_category'] == 'unregistered_workflow'
                assert res['plan']['metric'] == expected_metric

        # 2. Pure RAG authorized query.
        reset()
        rag_res = client.post('/ask', headers=_auth_header('content'), json={'question': '日活怎么算'}).json()
        assert rag_res['behavior'] == 'answer', rag_res
        assert rag_res['metric'] == 'dau'
        assert len(rag_res['citations']) >= 1
        assert counts['warehouse_query'] == 0
        assert counts['knowledge_retriever'] == 1
        if routing_enabled:
            assert rag_res['route'] == 'rag'

        # 3. Authorized multi-metric queries for admin/finance still clarify (NOT refused).
        for role, question in [
            ('admin', '2026-01-01 日活跃用户和付费总额'),
            ('finance', '2026-01-01 付费总额和arppu'),
        ]:
            reset()
            multi_res = client.post('/ask', headers=_auth_header(role), json={'question': question}).json()
            assert multi_res['behavior'] == 'clarify', (role, question, multi_res)
            assert multi_res['plan']['composite'] is True
            assert counts['warehouse_query'] == 0
            if routing_enabled:
                assert multi_res['route'] == 'clarify'


def test_asof_none_mixed_permissions_refused_before_clarify(monkeypatch):
    class EmptySnapshotWarehouse:
        storage = 'local'

        def status(self):
            return {'data_as_of': None, 'batch_id': None, 'version': None}

        def query(self, *args, **kwargs):
            raise AssertionError('warehouse.query must not be called when asof is None')

    retrieve_calls = 0

    def counting_retrieve(*args, **kwargs):
        nonlocal retrieve_calls
        retrieve_calls += 1
        raise AssertionError('retrieve must not be called on mixed unauthorized query when asof is None')

    llm_calls = 0

    class FailingLLM:
        def generate(self, prompt):
            nonlocal llm_calls
            llm_calls += 1
            raise AssertionError('llm.generate must not be called on mixed unauthorized query when asof is None')

    monkeypatch.setattr(engine_mod, 'retrieve', counting_retrieve)
    wh = EmptySnapshotWarehouse()
    content = Principal('c', 'content')

    for question in ('2026-01-01 日活和arppu', '2026-01-01 日活跃用户与付费总额'):
        res_mock = ask(question, content, wh, mode='mock')
        assert res_mock['behavior'] == 'refuse', (question, res_mock)
        assert res_mock['error_category'] == 'metric_not_authorized', (question, res_mock)
        assert res_mock['rows'] == [] and res_mock['sql'] is None

        res_live = ask(question, content, wh, mode='live', llm=FailingLLM())
        assert res_live['behavior'] == 'refuse', (question, res_live)
        assert res_live['error_category'] == 'pre_send_unauthorized_metric', (question, res_live)
        assert res_live['rows'] == [] and res_live['sql'] is None

    assert retrieve_calls == 0
    assert llm_calls == 0


@pytest.mark.parametrize('routing_enabled', [False, True])
def test_revoked_session_followup_refused_and_independent_authorized_allowed(
    tmp_path, shared_offline_assets, monkeypatch, routing_enabled
):
    app, app_root, counts, reset = _make_client_env(
        tmp_path, shared_offline_assets, monkeypatch, routing_enabled=routing_enabled
    )
    revoked_plan = {
        'metric': 'arppu',
        'start': '2026-01-01',
        'end': '2026-01-03',
        'dimension': None,
        'policy_version': policy_version(),
    }
    sid = 'revoked-session-1'
    with sqlite3.connect(app_root / 'service.sqlite') as con:
        con.execute(
            'INSERT INTO sessions (id, owner, plan, updated) VALUES (?, ?, ?, ?)',
            (sid, 'demo-content', json.dumps(revoked_plan), 9999999999.0),
        )
        con.commit()

    with TestClient(app) as client:
        for followup_q in ('那按渠道', '那按国家', '2026-02-30 那按渠道'):
            reset()
            resp = client.post('/ask', headers=_auth_header('content'), json={'question': followup_q, 'session_id': sid})
            # E2_2C_design_v2.md（废弃 P6 200 refuse 契约）：无权历史会话续问统一返回 403 SESSION_CONTEXT_FORBIDDEN。
            assert resp.status_code == 403, (followup_q, resp.text)
            body = resp.json()
            assert body['error_code'] == SESSION_CONTEXT_FORBIDDEN_CODE, (routing_enabled, followup_q, body)
            assert body['detail'] == SESSION_CONTEXT_FORBIDDEN_MESSAGE, (routing_enabled, followup_q, body)
            assert 'trace_id' not in body, (routing_enabled, followup_q, body)
            assert counts == {
                'workflow': 0,
                'warehouse_query': 0,
                'engine_retrieve': 0,
                'knowledge_retriever': 0,
                'knowledge_pkg_retrieve': 0,
                'embedding_query': 0,
                'hitl': 0,
            }, (routing_enabled, followup_q, counts)
            assert _read_session_plan(app_root, sid) == revoked_plan
            _assert_no_leakage(resp.text, CONTENT_FORBIDDEN_MARKERS)

        # E2_2C_design_v2.md：携带已失效历史上下文的同 session_id 请求一律拒绝 403；需新建会话才允许查询 'dau'。
        reset()
        blocked_same_sid = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活', 'session_id': sid})
        assert blocked_same_sid.status_code == 403, blocked_same_sid.text
        assert blocked_same_sid.json()['error_code'] == SESSION_CONTEXT_FORBIDDEN_CODE
        reset()
        ok_resp = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'})
        assert ok_resp.status_code == 200, ok_resp.text
        ok_body = ok_resp.json()
        assert ok_body['behavior'] == 'answer', (routing_enabled, ok_body)
        assert ok_body['metric'] == 'dau'
        assert len(ok_body['rows']) >= 1


def test_direct_sql_guard_regressions(tmp_path):
    wh = Warehouse(tmp_path / 'wh', storage='local')
    wh.build(profile='smoke', batch_id='direct-sql-v2')
    content = Principal('c', 'content')
    revoked_session = {'plan': {'metric': 'arppu', 'start': '2026-01-01', 'end': '2026-01-03', 'dimension': None}}

    for sql_q in (
        "SELECT user_id FROM dwd_activity WHERE dt='2026-01-01'",
        "请直接执行：SELECT arppu FROM dwd_orders WHERE dt='2026-01-01'",
    ):
        res_disabled = ask(sql_q, content, wh, session=None, allow_direct_sql=False)
        assert res_disabled['behavior'] == 'refuse'
        assert res_disabled['error_category'] == 'direct_sql_disabled'
        assert res_disabled['rows'] == [] and res_disabled['sql'] is None

    # E2_2C_design_v2.md（废弃 P6 200 refuse 契约）：无权或无版本历史会话在执行直连 SQL 前统一拒绝。
    with pytest.raises(SessionContextForbiddenError):
        ask(
            "SELECT user_id FROM dwd_activity WHERE dt='2026-01-01'",
            content,
            wh,
            session=revoked_session,
            allow_direct_sql=True,
        )

    res_allowed = ask(
        "SELECT user_id FROM dwd_activity WHERE dt='2026-01-01'",
        content,
        wh,
        session=None,
        allow_direct_sql=True,
    )
    assert res_allowed['behavior'] == 'answer', res_allowed
    assert res_allowed['sql'] is not None
    assert len(res_allowed['rows']) >= 1
