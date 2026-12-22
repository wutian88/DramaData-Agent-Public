"""E2-2C session history context authorization tests (strictly per E2_2C_design_v2.md).

Covers:
- Offline SQLite & PG Mock tests for Cases 01-09 (zero model/retrieval/SQL/DB side effects on 403).
- Real isolated PostgreSQL end-to-end verification for Case 10 (gated by STAGE2_APP_DSN).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

import agent.api as api_mod
import agent.engine as engine_mod
from agent.application_state import PgApplicationState
from agent.auth import Principal, policy_version
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.ingestion import generate_corpus
from agent.knowledge.service import KnowledgeService
from agent.knowledge.store import IndexStore
import agent.llm as llm_mod
from agent.router import route_ask
import agent.router as router_mod
import agent.session_auth as sa_mod
from agent.session_auth import (
    SESSION_CONTEXT_FORBIDDEN_CODE,
    SESSION_CONTEXT_FORBIDDEN_MESSAGE,
    SessionContextForbiddenError,
)
from metrics.catalog import catalog
from warehouse.engine import Warehouse

ROOT = Path(__file__).resolve().parents[1]

# Captured at import (collection) time, before any autouse fixture runs: the offline guard below
# intentionally strips STAGE2_APP_DSN from os.environ, so the PG case must remember the original value.
_DSN_AT_IMPORT = os.getenv('STAGE2_APP_DSN')


@pytest.fixture(autouse=True)
def _force_offline_auth(monkeypatch):
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setenv('LLM_ALLOW_LIVE', '0')
    monkeypatch.setenv('GEMINI_ALLOW_LIVE', '0')
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_PAID', '0')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_GEMINI', '0')
    monkeypatch.delenv('STAGE2_APP_DSN', raising=False)
    monkeypatch.delenv('STAGE2_SQLITE_ROLLBACK', raising=False)
    monkeypatch.delenv('AGENT_ROUTING_ENABLED', raising=False)


class _SpyWarehouse:
    storage = 'local'

    def __init__(self, inner: Warehouse):
        self._inner = inner
        self.query_calls = 0

    def current_batch(self):
        return self._inner.current_batch()

    def status(self):
        return self._inner.status()

    def inspect_freshness_and_quality(self, *args, **kwargs):
        return self._inner.inspect_freshness_and_quality(*args, **kwargs)

    def read_snapshot(self):
        parent = self

        class _Ctx:
            def __enter__(self):
                parent._ctx = parent._inner.read_snapshot()
                snap = parent._ctx.__enter__()

                class _SnapProxy:
                    storage = snap.storage
                    root = snap.root

                    def current_batch(self):
                        return snap.current_batch()

                    def status(self):
                        return snap.status()

                    def inspect_freshness_and_quality(self, *args, **kwargs):
                        return snap.inspect_freshness_and_quality(*args, **kwargs)

                    def query(self, *args, **kwargs):
                        parent.query_calls += 1
                        return snap.query(*args, **kwargs)

                return _SnapProxy()

            def __exit__(self, exc_type, exc, tb):
                return parent._ctx.__exit__(exc_type, exc, tb)

        return _Ctx()

    def query(self, *args, **kwargs):
        self.query_calls += 1
        return self._inner.query(*args, **kwargs)


class _SpyRetriever:
    def __init__(self, knowledge: KnowledgeService):
        self._knowledge = knowledge
        self.calls = 0

    def __call__(self, question: str, principal, **kwargs):
        self.calls += 1
        return self._knowledge.retrieve(question, principal, **kwargs)


class _FakePgState:
    """In-memory mock of PgApplicationState for offline PG-mode tests."""

    def __init__(self):
        self.sessions: dict[str, dict] = {}
        self.requests: dict[str, dict] = {}
        self.traces: dict[str, dict] = {}
        self.hitl_cases: dict[str, dict] = {}
        self.begin_calls = 0
        self.finish_calls = 0

    def get_session(self, session_id):
        row = self.sessions.get(session_id)
        if row is None:
            return None
        return dict(row, plan=json.loads(json.dumps(row['plan'])))

    def begin(self, request_id, session_id, owner, now):
        self.begin_calls += 1
        self.sessions.setdefault(session_id, {'owner': owner, 'plan': {}, 'updated': now})
        self.requests[request_id] = {'session_id': session_id, 'owner': owner, 'status': 'running'}

    def finish(self, request_id, session_id, owner, payload, *, status, plan=None, expected_policy_version=None):
        self.finish_calls += 1
        self.traces[request_id] = {'owner': owner, 'payload': {'policy_version': policy_version(), 'result': payload}}
        if plan is not None:
            self.sessions[session_id]['plan'] = plan
            self.sessions[session_id]['updated'] = datetime.now(timezone.utc).timestamp()

    def get_trace(self, trace_id):
        return self.traces.get(trace_id)

    def count_traces(self) -> int:
        return len(self.traces)


class _CountingStubLLM:
    def __init__(self):
        self.calls = 0

    def generate(self, prompt: str):
        self.calls += 1
        return {
            'text': json.dumps({'behavior': 'clarify', 'metric': None, 'start': None, 'end': None, 'dimension': None}),
            'finish_reason': 'stop',
            'model': 'stub',
            'usage': {},
        }


def _auth_header(role_or_token: str) -> dict[str, str]:
    tok = role_or_token if role_or_token.startswith('demo-') else f'demo-{role_or_token}'
    return {'Authorization': f'Bearer {tok}'}


def _tok_digest(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


@pytest.fixture(scope='module')
def _shared_module_assets(tmp_path_factory):
    """Build synthetic warehouse and knowledge index once per module."""
    base = tmp_path_factory.mktemp('e2_2c_assets')
    wh = Warehouse(base / 'wh', storage='local')
    wh.build(profile='smoke', batch_id='e2-2c-batch')
    corpus_dir = base / 'corpus'
    generate_corpus(ROOT, corpus_dir, variants=1)
    store = IndexStore(base / 'k_index', ROOT, FakeEmbedding(), corpus_dir)
    store.build()
    knowledge = KnowledgeService(store, clock=lambda: '2026-01-05')
    try:
        yield wh, knowledge
    finally:
        knowledge.close()


def _build_env(tmp_path: Path, shared_assets, monkeypatch, *, backend: str = 'sqlite', routing_enabled: bool = True, role_override: str | None = None):
    if role_override is not None:
        monkeypatch.setattr(
            api_mod.IdentitySource,
            'current',
            lambda self: {_tok_digest('demo-mutable'): Principal('u-mutable', role_override)},
        )

    wh, knowledge = shared_assets
    spy_wh = _SpyWarehouse(wh)
    spy_retriever = _SpyRetriever(knowledge)

    pg_state = _FakePgState() if backend == 'pg_mock' else None
    app_root = tmp_path / 'app'
    app = api_mod.create_app(
        root=app_root,
        warehouse=spy_wh,
        routing_enabled=routing_enabled,
        knowledge_retriever=spy_retriever,
        application_state=pg_state,
    )
    stub_llm = _CountingStubLLM()
    monkeypatch.setattr(engine_mod, 'provider', lambda *a, **kw: stub_llm)
    monkeypatch.setattr(llm_mod, 'provider', lambda *a, **kw: stub_llm)

    engine_retrieve_calls = 0
    orig_engine_retrieve = engine_mod.retrieve

    def spy_engine_retrieve(*args, **kwargs):
        nonlocal engine_retrieve_calls
        engine_retrieve_calls += 1
        return orig_engine_retrieve(*args, **kwargs)

    monkeypatch.setattr(engine_mod, 'retrieve', spy_engine_retrieve)

    def counters():
        return {
            'retriever': spy_retriever.calls,
            'engine_retrieve': engine_retrieve_calls,
            'model_generate': stub_llm.calls,
            'warehouse_query': spy_wh.query_calls,
        }

    def seed_session(sid: str, owner: str, plan: object):
        now = 9999999999.0
        if pg_state is not None:
            pg_state.sessions[sid] = {'owner': owner, 'plan': plan, 'updated': now}
        else:
            raw = plan if isinstance(plan, str) else json.dumps(plan, ensure_ascii=False)
            with sqlite3.connect(app_root / 'service.sqlite') as con:
                con.execute(
                    'INSERT OR REPLACE INTO sessions (id, owner, plan, updated) VALUES (?, ?, ?, ?)',
                    (sid, owner, raw, now),
                )
                con.commit()

    def read_session_plan(sid: str):
        if pg_state is not None:
            row = pg_state.sessions.get(sid)
            return row['plan'] if row else None
        with sqlite3.connect(app_root / 'service.sqlite') as con:
            row = con.execute('SELECT plan FROM sessions WHERE id = ?', (sid,)).fetchone()
            return json.loads(row[0]) if row else None

    def count_traces() -> int:
        if pg_state is not None:
            return len(pg_state.traces)
        with sqlite3.connect(app_root / 'service.sqlite') as con:
            return int(con.execute('SELECT COUNT(*) FROM traces').fetchone()[0])

    return app, counters, seed_session, read_session_plan, count_traces, pg_state, spy_wh, stub_llm


def _assert_403_no_leakage(resp, forbidden_tokens: tuple[str, ...] = ()):
    assert resp.status_code == 403, resp.text
    body = resp.json()
    assert body['error_code'] == SESSION_CONTEXT_FORBIDDEN_CODE, body
    assert body['detail'] == SESSION_CONTEXT_FORBIDDEN_MESSAGE, body
    assert 'trace_id' not in body, body
    assert set(body.keys()) == {'detail', 'error_code', 'request_id'}, body
    raw = resp.text
    for metric_id in catalog:
        assert metric_id not in raw, f'Leaked catalog metric {metric_id!r} in {raw}'
    for field_name in ('policy_version', 'catalog_version', 'metric', 'metrics', 'definitions', 'conflict_metrics', 'owner'):
        assert field_name not in raw, f'Leaked field {field_name!r} in {raw}'
    for extra_tok in forbidden_tokens:
        assert extra_tok not in raw, f'Leaked token {extra_tok!r} in {raw}'


# ---------------------------------------------------------------------------
# Cases 01 - 09 (Offline: SQLite & PG Mock + Direct Engine/Router Guards)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
@pytest.mark.parametrize('routing_enabled', [True, False])
def test_01_downgraded_user_followup_with_revoked_metric_returns_403(
    tmp_path, _shared_module_assets, monkeypatch, backend, routing_enabled
):
    """Case 01: Same owner downgraded after querying a paid metric -> 403 SESSION_CONTEXT_FORBIDDEN, zero side effects."""
    app, counters, _, read_session_plan, count_traces, pg_state, _, _ = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=routing_enabled
    )
    role_box = {'role': 'finance'}
    monkeypatch.setattr(
        api_mod.IdentitySource,
        'current',
        lambda self: {_tok_digest('demo-mutable'): Principal('u-mutable', role_box['role'])},
    )

    with TestClient(app) as client:
        first = client.post('/ask', headers=_auth_header('mutable'), json={'question': '2026-01-01 日活'})
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body['behavior'] == 'answer'
        assert first_body['metric'] == 'dau'
        sid = first_body['session_id']
        stored_plan = read_session_plan(sid)
        assert stored_plan['metric'] == 'dau'
        assert stored_plan['policy_version'] == policy_version()
        traces_before = count_traces()
        before_counts = counters()

        # Role changed from finance (allows dau) to ads (denies dau), keeping policy_version unchanged.
        role_box['role'] = 'ads'
        resp = client.post(
            '/ask',
            headers=_auth_header('mutable'),
            json={'question': '那按渠道', 'session_id': sid},
        )
        _assert_403_no_leakage(resp, forbidden_tokens=('日活', sid))
        assert counters() == before_counts
        assert read_session_plan(sid) == stored_plan
        assert count_traces() == traces_before
        if pg_state is not None:
            assert pg_state.begin_calls == 1
            assert pg_state.finish_calls == 1


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_02_downgraded_user_non_cue_followup_returns_403(tmp_path, _shared_module_assets, monkeypatch, backend):
    """Case 02: Non-_FOLLOWUP_CUES follow-up, RAG question, and direct engine/router calls all fail-closed 403."""
    app, counters, seed_session, read_session_plan, count_traces, _, spy_wh, stub_llm = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=True
    )
    stored_plan = {
        'metric': 'arppu',
        'start': '2026-01-01',
        'end': '2026-01-03',
        'dimension': None,
        'policy_version': policy_version(),
    }
    sid = 'sess-non-cue-02'
    with TestClient(app) as client:
        seed_session(sid, 'demo-content', stored_plan)
        traces_before = count_traces()
        for q in ('上周整体趋势怎么样', '日活口径怎么算', '换个维度对比一下'):
            before = counters()
            resp = client.post('/ask', headers=_auth_header('content'), json={'question': q, 'session_id': sid})
            _assert_403_no_leakage(resp)
            assert counters() == before
            assert count_traces() == traces_before
            assert read_session_plan(sid) == stored_plan

    downgraded = Principal('demo-content', 'content')
    session_wrap = {'plan': stored_plan}
    with pytest.raises(SessionContextForbiddenError):
        route_ask('上周怎么样', downgraded, spy_wh, session=session_wrap, knowledge_retriever=lambda *a, **kw: pytest.fail('retriever called'))
    with pytest.raises(SessionContextForbiddenError):
        engine_mod.plan_live_question('上周怎么样', downgraded, '2026-01-05', session=session_wrap, llm=stub_llm)
    assert stub_llm.calls == 0
    with pytest.raises(SessionContextForbiddenError):
        engine_mod.ask('上周怎么样', downgraded, spy_wh, session=session_wrap, mode='mock')
    with pytest.raises(SessionContextForbiddenError):
        engine_mod.ask('日活怎么算', downgraded, spy_wh, session=session_wrap, mode='live', llm=stub_llm)
    assert stub_llm.calls == 0


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_03_previous_missing_policy_version_returns_403(tmp_path, _shared_module_assets, monkeypatch, backend):
    """Case 03: Non-empty previous plan missing policy_version key -> 403 across all entry points."""
    app, counters, seed_session, _, count_traces, _, spy_wh, stub_llm = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=True
    )
    sid = 'sess-missing-pv-03'
    plan_no_pv = {'metric': 'dau', 'start': '2026-01-01', 'end': '2026-01-03', 'dimension': None}
    with TestClient(app) as client:
        seed_session(sid, 'demo-content', plan_no_pv)
        before = counters()
        resp = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': sid})
        _assert_403_no_leakage(resp)
        assert counters() == before
        assert count_traces() == 0

    principal = Principal('demo-content', 'content')
    for fn in (
        lambda: route_ask('那按渠道', principal, spy_wh, session={'plan': plan_no_pv}),
        lambda: engine_mod.plan_live_question('那按渠道', principal, '2026-01-05', session={'plan': plan_no_pv}, llm=stub_llm),
        lambda: engine_mod.ask('那按渠道', principal, spy_wh, session={'plan': plan_no_pv}, mode='mock'),
    ):
        with pytest.raises(SessionContextForbiddenError):
            fn()
    assert stub_llm.calls == 0


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
@pytest.mark.parametrize(
    'bad_plan',
    [
        {'metric': 'dau', 'policy_version': ''},
        {'metric': 'dau', 'policy_version': '   '},
        {'metric': 'dau', 'policy_version': None},
        {'metric': 'dau', 'policy_version': 123},
        {'metric': 'dau', 'policy_version': True},
        {'metric': 'dau', 'policy_version': ['v1']},
        {'metric': 'dau', 'policy_version': {'v': 1}},
        ['not-a-dict'],
        'raw-string-plan',
        12345,
        '{corrupted-json',
    ],
)
def test_04_previous_empty_or_non_str_policy_version_returns_403(tmp_path, _shared_module_assets, monkeypatch, backend, bad_plan):
    """Case 04: Empty, whitespace, None, non-str policy_version or malformed plan -> 403 (never 500)."""
    if backend == 'pg_mock' and bad_plan == '{corrupted-json':
        pytest.skip('Raw invalid JSON text only applies to SQLite text column')
    app, counters, seed_session, _, count_traces, _, _, _ = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=True
    )
    sid = 'sess-bad-pv-04'
    with TestClient(app) as client:
        seed_session(sid, 'demo-content', bad_plan)
        before = counters()
        resp = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': sid})
        _assert_403_no_leakage(resp)
        assert counters() == before
        assert count_traces() == 0


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
@pytest.mark.parametrize('routing_enabled', [True, False])
def test_05_policy_version_drift_returns_403(tmp_path, _shared_module_assets, monkeypatch, backend, routing_enabled):
    """Case 05: Policy version drift between session creation and follow-up -> 403 (P6 200-refuse deprecated)."""
    app, counters, seed_session, read_session_plan, count_traces, _, _, stub_llm = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=routing_enabled
    )
    old_plan = {
        'metric': 'dau',
        'start': '2026-01-01',
        'end': '2026-01-03',
        'dimension': None,
        'policy_version': 'policy-old-v0',
    }
    sid = 'sess-drift-05'
    with TestClient(app) as client:
        seed_session(sid, 'demo-content', old_plan)
        before = counters()
        q = '日活怎么算' if not routing_enabled else '那按渠道'
        resp = client.post('/ask', headers=_auth_header('content'), json={'question': q, 'session_id': sid})
        _assert_403_no_leakage(resp, forbidden_tokens=('policy-old-v0',))
        assert counters() == before
        assert count_traces() == 0
        assert read_session_plan(sid) == old_plan

    principal = Principal('demo-content', 'content')
    with pytest.raises(SessionContextForbiddenError):
        engine_mod.plan_live_question('那按渠道', principal, '2026-01-05', session={'plan': old_plan}, llm=stub_llm)
    assert stub_llm.calls == 0


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
@pytest.mark.parametrize('attacker_role', ['ads', 'admin'])
def test_06_cross_owner_followup_returns_403_indistinguishable(tmp_path, _shared_module_assets, monkeypatch, backend, attacker_role):
    """Case 06: Cross-owner follow-up (including admin) returns same 403 body shape as downgraded user."""
    app, counters, seed_session, read_session_plan, count_traces, _, _, _ = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=True
    )
    sid_owner = 'sess-owner-06'
    sid_downgraded = 'sess-downgraded-06'
    owner_plan = {
        'metric': 'dau',
        'start': '2026-01-01',
        'end': '2026-01-03',
        'dimension': None,
        'policy_version': policy_version(),
    }
    revoked_plan = {
        'metric': 'arppu',
        'start': '2026-01-01',
        'end': '2026-01-03',
        'dimension': None,
        'policy_version': policy_version(),
    }
    with TestClient(app) as client:
        seed_session(sid_owner, 'demo-content', owner_plan)
        seed_session(sid_downgraded, 'demo-content', revoked_plan)
        before = counters()

        cross_resp = client.post(
            '/ask',
            headers=_auth_header(attacker_role),
            json={'question': '那按渠道', 'session_id': sid_owner},
        )
        downgrade_resp = client.post(
            '/ask',
            headers=_auth_header('content'),
            json={'question': '那按渠道', 'session_id': sid_downgraded},
        )

        _assert_403_no_leakage(cross_resp, forbidden_tokens=(sid_owner, 'demo-content'))
        _assert_403_no_leakage(downgrade_resp, forbidden_tokens=(sid_downgraded,))

        cross_body = cross_resp.json()
        down_body = downgrade_resp.json()
        assert cross_body['error_code'] == down_body['error_code'] == SESSION_CONTEXT_FORBIDDEN_CODE
        assert cross_body['detail'] == down_body['detail'] == SESSION_CONTEXT_FORBIDDEN_MESSAGE
        assert set(cross_body.keys()) == set(down_body.keys())
        assert counters() == before
        assert read_session_plan(sid_owner) == owner_plan
        assert count_traces() == 0


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
@pytest.mark.parametrize(
    'multi_plan_extra',
    [
        {'metrics': ['dau', 'arppu']},
        {'definitions': {'dau': 'ok', 'gross_pay': 'secret'}},
        {'conflict_metrics': ['dau', 'ad_spend']},
        {'metric': ['dau', 'arppu']},
    ],
)
def test_07_multi_metric_previous_partial_unauthorized_returns_403(
    tmp_path, _shared_module_assets, monkeypatch, backend, multi_plan_extra
):
    """Case 07: Any unauthorized metric among multiple historical metrics causes overall 403, zero partial allow."""
    app, counters, seed_session, _, count_traces, _, _, _ = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=True
    )
    sid = 'sess-multi-07'
    plan = {
        'metric': 'dau',
        'start': '2026-01-01',
        'end': '2026-01-03',
        'dimension': None,
        'policy_version': policy_version(),
    }
    plan.update(multi_plan_extra)
    with TestClient(app) as client:
        seed_session(sid, 'demo-content', plan)
        before = counters()
        resp = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': sid})
        _assert_403_no_leakage(resp, forbidden_tokens=('secret',))
        assert counters() == before
        assert count_traces() == 0


@pytest.mark.parametrize('backend', ['sqlite', 'pg_mock'])
def test_08_authorized_consistent_followup_returns_200_no_regression(tmp_path, _shared_module_assets, monkeypatch, backend):
    """Case 08: Same owner, unchanged role/permissions, consistent policy_version -> 200 follow-up succeeds."""
    app, _, _, read_session_plan, _, _, _, _ = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend=backend, routing_enabled=True
    )
    with TestClient(app) as client:
        first = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'})
        assert first.status_code == 200, first.text
        b1 = first.json()
        assert b1['behavior'] == 'answer' and b1['metric'] == 'dau'
        sid = b1['session_id']

        second = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': sid})
        assert second.status_code == 200, second.text
        b2 = second.json()
        assert b2['behavior'] == 'answer', b2
        assert b2['metric'] == 'dau'
        assert b2['plan']['dimension'] == 'install_channel'
        assert b2['plan']['policy_version'] == policy_version()
        saved = read_session_plan(sid)
        assert saved['metric'] == 'dau'
        assert saved['dimension'] == 'install_channel'
        assert saved['policy_version'] == policy_version()


def test_09_403_response_zero_leakage_across_all_scenarios(tmp_path, _shared_module_assets, monkeypatch):
    """Case 09: Direct API & helper audit verifying zero leakage of metric IDs, field names, or trace_id."""
    app, _, seed_session, _, _, pg_state, _, _ = _build_env(
        tmp_path, _shared_module_assets, monkeypatch, backend='pg_mock', routing_enabled=True
    )
    scenarios = {
        's-revoked': {'metric': 'gross_pay', 'policy_version': policy_version(), 'trace_id': 'TRACE_SECRET_09A'},
        's-missing': {'metric': 'dau'},
        's-empty': {'metric': 'dau', 'policy_version': ''},
        's-drift': {'metric': 'dau', 'policy_version': 'POLICY_SECRET_09B'},
        's-multi': {'metric': 'dau', 'definitions': {'ad_spend': 'SECRET_DEF'}, 'policy_version': policy_version()},
    }
    with TestClient(app) as client:
        for sid, plan in scenarios.items():
            seed_session(sid, 'demo-content', plan)
            resp = client.post('/ask', headers=_auth_header('content'), json={'question': '继续查', 'session_id': sid})
            _assert_403_no_leakage(
                resp,
                forbidden_tokens=('TRACE_SECRET_09A', 'POLICY_SECRET_09B', 'SECRET_DEF', sid, 'demo-content'),
            )
        # Also trigger Insertion Point 1b (in-transaction re-read after begin()) to confirm trace_id omitted.
        pg_state.sessions['s-in-tx'] = {'owner': 'demo-content', 'plan': {}, 'updated': 9999999999.0}
        orig_get = pg_state.get_session
        calls = {'n': 0}

        def race_get_session(sid):
            calls['n'] += 1
            if calls['n'] >= 2:
                return {'owner': 'demo-content', 'plan': {'metric': 'arppu', 'policy_version': policy_version()}, 'updated': 9999999999.0}
            return orig_get(sid)

        monkeypatch.setattr(pg_state, 'get_session', race_get_session)
        race_resp = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': 's-in-tx'})
        _assert_403_no_leakage(race_resp, forbidden_tokens=('s-in-tx',))


def test_11_direct_sql_with_valid_session_is_allowed(tmp_path):
    """Pure addition: allow_direct_sql=True with an authorized, version-consistent session is not blocked
    by Insertion Point 4 and proceeds to direct SQL execution (positive pass-through)."""
    wh = Warehouse(tmp_path / 'wh', storage='local')
    wh.build(profile='smoke', batch_id='direct-sql-e2-2c')
    principal = Principal('c', 'content')
    valid_session = {
        'plan': {
            'metric': 'dau',
            'start': '2026-01-01',
            'end': '2026-01-03',
            'dimension': None,
            'policy_version': policy_version(),
        }
    }
    res = engine_mod.ask(
        "SELECT user_id FROM dwd_activity WHERE dt='2026-01-01'",
        principal,
        wh,
        session=valid_session,
        allow_direct_sql=True,
    )
    assert res['behavior'] == 'answer', res
    assert res['sql'] is not None
    assert len(res['rows']) >= 1


def test_12_direct_sql_guard_early_exit_precedes_session_validation(tmp_path):
    """Insertion Point 4 must sit *after* the stateless direct-SQL guard: an unauthorized,
    policy-version-less historical session with allow_direct_sql=False still returns
    direct_sql_disabled and never raises SessionContextForbiddenError."""
    wh = Warehouse(tmp_path / 'wh', storage='local')
    wh.build(profile='smoke', batch_id='direct-sql-e2-2c')
    principal = Principal('c', 'content')
    revoked_session = {'plan': {'metric': 'arppu', 'start': '2026-01-01', 'end': '2026-01-03', 'dimension': None}}

    for sql_q in (
        "SELECT user_id FROM dwd_activity WHERE dt='2026-01-01'",
        "请直接执行：SELECT arppu FROM dwd_orders WHERE dt='2026-01-01'",
    ):
        res = engine_mod.ask(sql_q, principal, wh, session=revoked_session, allow_direct_sql=False)
        assert res['behavior'] == 'refuse', res
        assert res['error_category'] == 'direct_sql_disabled'
        assert res['rows'] == [] and res['sql'] is None


# ---------------------------------------------------------------------------
# Case 10: Real Isolated PostgreSQL End-to-End Verification
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _DSN_AT_IMPORT, reason='requires isolated stage 2 database')
def test_10_pg_e2e_session_context_all_scenarios(tmp_path, _shared_module_assets, monkeypatch):
    """Case 10: Real isolated PG verification of Cases 01-09 against app_state.sessions/requests/traces."""
    monkeypatch.setenv('STAGE2_APP_DSN', _DSN_AT_IMPORT)
    monkeypatch.delenv('STAGE2_SQLITE_ROLLBACK', raising=False)
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')

    wh, knowledge = _shared_module_assets
    spy_wh = _SpyWarehouse(wh)
    spy_retriever = _SpyRetriever(knowledge)

    role_box = {'role': 'finance'}
    app = api_mod.create_app(
        root=tmp_path / 'pg_app',
        warehouse=spy_wh,
        routing_enabled=True,
        knowledge_retriever=spy_retriever,
    )
    monkeypatch.setattr(
        api_mod.IdentitySource,
        'current',
        lambda self: {
            _tok_digest('demo-mutable'): Principal('u-pg-mutable', role_box['role']),
            _tok_digest('demo-content'): Principal('u-pg-content', 'content'),
            _tok_digest('demo-ads'): Principal('u-pg-ads', 'ads'),
            _tok_digest('demo-admin'): Principal('u-pg-admin', 'admin'),
        },
    )
    state = PgApplicationState(os.environ['STAGE2_APP_DSN'])
    try:
        with TestClient(app) as client:
            # 1. Create valid session with finance metric 'dau' & verify follow-up 200 while authorized.
            r1 = client.post('/ask', headers=_auth_header('mutable'), json={'question': '2026-01-01 日活'})
            assert r1.status_code == 200, r1.text
            b1 = r1.json()
            assert b1['behavior'] == 'answer' and b1['metric'] == 'dau'
            sid_fin = b1['session_id']
            row_fin = state.get_session(sid_fin)
            assert row_fin['plan']['policy_version'] == policy_version()

            r_ok = client.post('/ask', headers=_auth_header('mutable'), json={'question': '那按渠道', 'session_id': sid_fin})
            assert r_ok.status_code == 200, r_ok.text
            assert r_ok.json()['plan']['dimension'] == 'install_channel'
            saved_fin_plan = state.get_session(sid_fin)['plan']

            # 2. Downgrade owner to 'ads' (denies dau) -> cue & non-cue follow-up both 403, zero warehouse/retriever calls, plan unchanged.
            role_box['role'] = 'ads'
            for q in ('那按计划', '上周对比情况呢'):
                q_calls, r_calls = spy_wh.query_calls, spy_retriever.calls
                r_down = client.post('/ask', headers=_auth_header('mutable'), json={'question': q, 'session_id': sid_fin})
                _assert_403_no_leakage(r_down, forbidden_tokens=(sid_fin,))
                assert (spy_wh.query_calls, spy_retriever.calls) == (q_calls, r_calls)
                assert state.get_session(sid_fin)['plan'] == saved_fin_plan

            # 3. Cross-owner follow-up (normal user & admin) -> indistinguishable 403.
            r_valid = client.post('/ask', headers=_auth_header('content'), json={'question': '2026-01-01 日活'})
            assert r_valid.status_code == 200, r_valid.text
            sid_content = r_valid.json()['session_id']
            saved_content_plan = state.get_session(sid_content)['plan']
            for attacker in ('ads', 'admin'):
                r_cross = client.post('/ask', headers=_auth_header(attacker), json={'question': '那按渠道', 'session_id': sid_content})
                _assert_403_no_leakage(r_cross, forbidden_tokens=(sid_content,))
                assert state.get_session(sid_content)['plan'] == saved_content_plan

            # 4. Missing, empty, non-str policy_version, malformed plan, and multi-metric unauthorized in real PG.
            now_pg = datetime.now(timezone.utc)
            pg_bad_sessions = [
                ('pg-sess-missing-pv', {'metric': 'dau', 'start': '2026-01-01', 'end': '2026-01-03'}),
                ('pg-sess-empty-pv', {'metric': 'dau', 'policy_version': ''}),
                ('pg-sess-nonstr-pv', {'metric': 'dau', 'policy_version': 123}),
                ('pg-sess-malformed', ['bad-plan-list']),
                ('pg-sess-multi', {'metric': 'dau', 'definitions': {'arppu': 'secret'}, 'policy_version': policy_version()}),
            ]
            with state._pool.connection() as db:
                for bad_sid, bad_plan in pg_bad_sessions:
                    db.execute(
                        'INSERT INTO app_state.sessions (id, owner, plan, updated) VALUES (%s,%s,%s,%s) '
                        'ON CONFLICT (id) DO UPDATE SET owner=EXCLUDED.owner, plan=EXCLUDED.plan, updated=EXCLUDED.updated',
                        (bad_sid, 'u-pg-content', state._jsonb(bad_plan), now_pg),
                    )
            for bad_sid, _ in pg_bad_sessions:
                q_calls, r_calls = spy_wh.query_calls, spy_retriever.calls
                r_bad = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': bad_sid})
                _assert_403_no_leakage(r_bad, forbidden_tokens=(bad_sid, 'secret'))
                assert (spy_wh.query_calls, spy_retriever.calls) == (q_calls, r_calls)

            # 5. Policy version drift on valid PG session -> 403, zero side effects.
            for mod in (api_mod, sa_mod, router_mod, engine_mod):
                monkeypatch.setattr(mod, 'policy_version', lambda: 'drifted-pg-policy-v99')
            q_calls, r_calls = spy_wh.query_calls, spy_retriever.calls
            r_drift = client.post('/ask', headers=_auth_header('content'), json={'question': '那按渠道', 'session_id': sid_content})
            _assert_403_no_leakage(r_drift, forbidden_tokens=(sid_content,))
            assert (spy_wh.query_calls, spy_retriever.calls) == (q_calls, r_calls)
            assert state.get_session(sid_content)['plan'] == saved_content_plan
    finally:
        state.close()


def test_11_compare_pair_session_fail_closed_on_role_downgrade(tmp_path, monkeypatch):
    """Verify /compare persists policy_version and rejects role-downgraded pair sessions before warehouse access."""
    class _PairWh:
        storage = 'local'

        def status(self):
            return {'batch_id': 'pair-b1', 'version': 1, 'data_as_of': '2026-01-14'}

    def _run_compare(q, principal, warehouse, service, generate, slot):
        with slot():
            parts = [
                {'metric': k, 'behavior': 'answer', 'plan': {'start': '2026-01-01', 'end': '2026-01-02', 'dimension': 'dt'}, 'rows': [{'value': 2}]}
                for k in ('dau', 'new_users')
            ]
            return {'plan': {'metrics': ['dau', 'new_users'], 'start': '2026-01-01', 'end': '2026-01-02', 'dimension': 'dt'}, 'parts': parts, 'batch': 'pair-b1'}, None

    monkeypatch.setattr('agent.pair_route.analyze', lambda q, p, w, s, g, slot=None: _run_compare(q, p, w, s, g, slot)[0])
    app = api_mod.create_app(root=tmp_path, warehouse=_PairWh(), pair_runtime=(None, None))
    headers = _auth_header('content')
    with TestClient(app) as client:
        first = client.post('/compare', headers=headers, json={'question': '2026-01-01 至 2026-01-02 日活和新增用户按天展示'})
        assert first.status_code == 200, first.text
        body = first.json()
        sid = body['session_id']
        assert body['plan']['policy_version'] == policy_version()
        # Same role follow-up passes session auth and calls compare cleanly.
        follow = client.post('/compare', headers=headers, json={'question': '同期改看新增用户和日活', 'session_id': sid})
        assert follow.status_code == 200, follow.text
        # Simulate role downgrade removing 'dau' (pair metric[0]) -> fail-closed 403 SESSION_CONTEXT_FORBIDDEN before warehouse!
        monkeypatch.setattr('agent.session_auth.allowed_metric', lambda user, code: code == 'new_users')
        blocked = client.post('/compare', headers=headers, json={'question': '再看上一期', 'session_id': sid})
        _assert_403_no_leakage(blocked, forbidden_tokens=('dau', 'new_users', sid))
