"""Focused tests for AGT Next 4 fixes: atomic Qdrant creation, citation integrity,
degradation/unavailability observability, init cooldown, and stat-validated fast path."""
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent import observability as obs
from agent.api import create_app
from agent.auth import allowed_metric, authenticate
from agent.knowledge import answer as kn_answer
from agent.knowledge import service as kn_service
from agent.knowledge import vector as kn_vector
from agent.knowledge.validation import source_validation_worker
from warehouse.engine import Warehouse


def _synthetic_chunks():
    c1 = {
        'chunk_id': 'a' * 32,
        'doc_id': 'm1-dau',
        'path': 'metrics/m1.yaml',
        'paragraph': 'dau',
        'metric': 'dau',
        'roles': ['admin', 'content', 'finance'],
        'status': 'current',
        'valid_from': '2026-01-01',
        'valid_to': None,
        'text': 'dau 日活定义',
    }
    c2 = {
        'chunk_id': 'b' * 32,
        'doc_id': 'm1-gross_pay',
        'path': 'metrics/m1.yaml',
        'paragraph': 'gross_pay',
        'metric': 'gross_pay',
        'roles': ['admin', 'finance'],
        'status': 'current',
        'valid_from': '2026-01-01',
        'valid_to': None,
        'text': 'gross_pay 付费总额定义',
    }
    return [c1, c2], [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]]


def test_atomic_local_qdrant_interrupted_build_leaves_no_partial_dir(tmp_path, monkeypatch):
    chunks, vectors = _synthetic_chunks()
    target = tmp_path / 'qdrant_atomic'

    real_populate = kn_vector._populate_and_check
    called = {'n': 0}

    def fail_once(client, models, name, ch, ve, dim, **kw):
        called['n'] += 1
        if called['n'] == 1:
            client.create_collection(
                name,
                vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE),
            )
            raise RuntimeError('simulated crash mid-upsert')
        return real_populate(client, models, name, ch, ve, dim, **kw)

    monkeypatch.setattr(kn_vector, '_populate_and_check', fail_once)
    with pytest.raises(RuntimeError, match='simulated crash mid-upsert'):
        kn_vector.QdrantVectors(chunks, vectors, 4, path=target)

    assert not target.exists()
    assert not list(tmp_path.glob('.building-*'))

    # Retry succeeds atomically
    qv = kn_vector.QdrantVectors(chunks, vectors, 4, path=target)
    try:
        assert target.exists()
        assert (target / 'meta.json').exists()
        hits = qv.search([1.0, 0.0, 0.0, 0.0], 'admin', 2, as_of='2026-01-14')
        assert hits[0][0] == 'a' * 32
    finally:
        qv.close()


def test_existing_tampered_local_qdrant_still_fails_closed(tmp_path):
    chunks, vectors = _synthetic_chunks()
    target = tmp_path / 'qdrant_tampered'
    qv = kn_vector.QdrantVectors(chunks, vectors, 4, path=target)
    qv.close()

    # Delete one point to simulate partial/tampered existing store
    from qdrant_client import QdrantClient
    import uuid
    cl = QdrantClient(path=str(target), force_disable_check_same_thread=True)
    cl.delete(kn_vector.COLLECTION, points_selector=[str(uuid.UUID('b' * 32))])
    cl.close()

    with pytest.raises(ValueError, match='vector count integrity mismatch'):
        kn_vector.QdrantVectors(chunks, vectors, 4, path=target)
    # Must NOT auto-delete existing directory
    assert target.exists()


def test_explain_observability_unavailable_and_degraded(monkeypatch):
    obs.REGISTRY.reset() if hasattr(obs.REGISTRY, 'reset') else None
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    principal = authenticate('demo-admin')

    def boom_retriever(q, p, k):
        raise RuntimeError('store offline')

    token = obs.bind_request_id('req-unavail-001')
    try:
        res = kn_answer.explain('dau', principal, retriever=boom_retriever)
    finally:
        obs.reset_request_id(token)
    assert res['behavior'] == 'refuse'
    assert res['citations'] == []
    samples = obs.parse_prometheus(obs.REGISTRY.render())
    assert samples.get((
        'dramadata_knowledge_outcomes_total',
        frozenset({('behavior', 'refuse'), ('reason_code', 'RETRIEVAL_UNAVAILABLE'), ('citations', 'empty')}),
    ), 0) >= 1.0
    assert any(
        name == 'dramadata_stage_duration_seconds_count'
        and ('stage', 'knowledge') in labels
        and ('outcome', 'unavailable') in labels
        for (name, labels) in samples
    )

    def degraded_retriever(q, p, k):
        return {
            'status': 'ok',
            'index_id': 'idx-test',
            'degraded': ['vector'],
            'chunks': [],
        }

    token = obs.bind_request_id('req-degraded-001')
    try:
        res2 = kn_answer.explain('dau', principal, retriever=degraded_retriever)
    finally:
        obs.reset_request_id(token)
    assert res2['degraded'] == ['vector']
    samples2 = obs.parse_prometheus(obs.REGISTRY.render())
    assert any(
        name == 'dramadata_knowledge_degraded_total'
        for (name, _labels) in samples2
    )


def test_init_failure_cooldown_avoids_repeated_retries(tmp_path, monkeypatch):
    idx_dir = tmp_path / 'indexes-fake'
    idx_dir.mkdir(parents=True)
    (idx_dir / 'CURRENT.json').write_text(json.dumps({'index_id': 'deadbeef'}), encoding='utf-8')
    monkeypatch.setenv('KNOWLEDGE_STORE', str(tmp_path))
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')
    monkeypatch.setenv('KNOWLEDGE_INIT_RETRY_COOLDOWN_SECONDS', '30')
    kn_service.close_configured_service()

    calls = {'n': 0}
    from agent.knowledge import backends as kn_backends
    def fake_create_store(*args, **kwargs):
        calls['n'] += 1
        raise ValueError('bad index')

    monkeypatch.setattr(kn_backends, 'create_store', fake_create_store)
    try:
        with pytest.raises(ValueError, match='bad index'):
            kn_service.configured_service()
        with pytest.raises(ValueError, match='bad index'):
            kn_service.configured_service()
        assert calls['n'] == 1
    finally:
        kn_service.close_configured_service()


def test_same_http_response_citation_matches_metric_and_permissions(tmp_path, monkeypatch):
    env_ks = os.getenv('KNOWLEDGE_STORE', '').strip()
    isolated_ks = Path(env_ks) if env_ks else (tmp_path / 'missing_knowledge_store')
    if not (isolated_ks / 'indexes-fake' / 'CURRENT.json').exists():
        pytest.skip('isolated knowledge_store copy not present')
    idx_id = json.loads((isolated_ks / 'indexes-fake' / 'CURRENT.json').read_text(encoding='utf-8'))['index_id']
    chunks_raw = json.loads((isolated_ks / 'indexes-fake' / 'versions' / idx_id / 'chunks.json').read_text(encoding='utf-8'))
    chunks_by_id = {c['chunk_id']: c for c in chunks_raw}

    monkeypatch.setenv('KNOWLEDGE_STORE', str(isolated_ks))
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_GEMINI', '0')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_PAID', '0')
    monkeypatch.setenv('KNOWLEDGE_PREWARM', '0')
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'live')
    monkeypatch.setenv('LLM_ALLOW_LIVE', '0')
    kn_service.close_configured_service()

    wh = Warehouse(tmp_path / 'wh', storage='local')
    wh.build(profile='smoke', batch_id='next4-cit-test')

    from agent import question_service as qs
    from agent.auth import policy_version
    from metrics.catalog import catalog, catalog_version
    def stub_plan(question, user, asof, session=None, allow_direct_sql=False):
        if '付费总额' in question:
            if not allowed_metric(user, 'gross_pay'):
                return {'status': 'terminal', 'result': {'behavior': 'refuse', 'answer': '无权', 'rows': [], 'sql': None, 'metric': None, 'definition': '', 'data_as_of': asof, 'trace': [], 'plan': {}, 'mode': 'live'}}
            m = 'gross_pay'
        else:
            m = 'dau'
        return {
            'status': 'execute',
            'started': time.perf_counter(),
            'plan': {'metric': m, 'start': '2026-01-01', 'end': asof, 'dimension': None},
            'metric': m,
            'definition': catalog[m]['definition'],
            'trace': [],
            'captured_catalog_version': catalog_version(),
            'captured_policy_version': policy_version(),
        }

    monkeypatch.setattr(qs, 'plan_live_question', stub_plan)
    app = create_app(root=tmp_path / 'wh', storage='local', warehouse=wh, routing_enabled=False)
    try:
        with TestClient(app) as client:
            # Authorized admin -> dau
            r_dau = client.post('/ask', headers={'Authorization': 'Bearer demo-admin'}, json={'question': '查询 2026-01-01 到 2026-01-14 日活'})
            assert r_dau.status_code == 200
            b_dau = r_dau.json()
            assert b_dau['behavior'] == 'answer' and b_dau['metric'] == 'dau'
            assert len(b_dau['citations']) >= 1
            for cit in b_dau['citations']:
                assert cit['index_id'] == idx_id
                assert cit['path'] == 'metrics/m1.yaml'
                ch = chunks_by_id[cit['chunk_id']]
                assert ch['metric'] == 'dau'
                assert 'admin' in ch['roles']

            # Authorized admin -> gross_pay
            r_gp = client.post('/ask', headers={'Authorization': 'Bearer demo-admin'}, json={'question': '查询 2026-01-01 到 2026-01-14 付费总额'})
            assert r_gp.status_code == 200
            b_gp = r_gp.json()
            assert b_gp['behavior'] == 'answer' and b_gp['metric'] == 'gross_pay'
            assert len(b_gp['citations']) >= 1
            assert chunks_by_id[b_gp['citations'][0]['chunk_id']]['metric'] == 'gross_pay'

            # Unauthorized content -> gross_pay (refuse, ZERO citations, NO leakage)
            r_deny = client.post('/ask', headers={'Authorization': 'Bearer demo-content'}, json={'question': '查询 2026-01-01 到 2026-01-14 付费总额'})
            assert r_deny.status_code == 200
            b_deny = r_deny.json()
            assert b_deny['behavior'] == 'refuse'
            assert b_deny['citations'] == []
            assert 'gross_pay' not in json.dumps(b_deny, ensure_ascii=False)
    finally:
        kn_service.close_configured_service()


def test_source_validation_worker_stat_fast_path_and_detects_change(tmp_path, monkeypatch):
    from multiprocessing import Pipe
    from agent.knowledge import validation as val

    idx = tmp_path / 'idx'
    idx.mkdir()
    for name in ('manifest.json', 'chunks.json', 'vectors.json', 'lexical.sqlite'):
        (idx / name).write_text('x', encoding='utf-8')
    root = tmp_path / 'root'
    (root / 'metrics').mkdir(parents=True)
    (root / 'metrics' / 'm1.yaml').write_text('m1', encoding='utf-8')
    (root / 'docs' / 'knowledge').mkdir(parents=True)
    (root / 'docs' / 'knowledge' / 'approved_rules.json').write_text('{}', encoding='utf-8')

    calls = {'validate': 0}
    monkeypatch.setattr(val, 'validate_index_files', lambda d, c: (calls.__setitem__('validate', calls['validate'] + 1) or {'index_id': 'idx'}))
    monkeypatch.setattr(val, 'load_sources', lambda r, cp, max_bytes: ({}, []))
    monkeypatch.setattr(val, 'index_identity', lambda s, e, c: 'idx')

    a, b = Pipe()
    import threading
    t = threading.Thread(
        target=source_validation_worker,
        args=(b, str(root), None, 'fake', {'max_source_bytes': 1024}, str(idx)),
        daemon=True,
    )
    t.start()
    assert a.recv() == {'ready': True}
    # First call hashes
    a.send('check')
    assert a.recv() == {'index_id': 'idx'}
    assert calls['validate'] == 1
    # Second call unchanged -> fast path
    a.send('check')
    assert a.recv() == {'index_id': 'idx'}
    assert calls['validate'] == 1
    # Modify file -> must re-validate!
    time.sleep(0.02)
    (idx / 'chunks.json').write_text('changed_content', encoding='utf-8')
    a.send('check')
    assert a.recv() == {'index_id': 'idx'}
    assert calls['validate'] == 2
    a.close()
    t.join(timeout=2)


def test_existing_local_dir_missing_collection_fails_closed(tmp_path):
    chunks, vectors = _synthetic_chunks()
    target = tmp_path / 'wiped_existing'
    target.mkdir()
    (target / 'meta.json').write_text('{"collections":{},"aliases":{}}', encoding='utf-8')
    with pytest.raises(ValueError, match='vector collection missing'):
        kn_vector.QdrantVectors(chunks, vectors, 4, path=target)


def test_duckdb_pool_evicts_oldest_non_empty_bucket():
    from warehouse import engine as eng
    class _DummyCon:
        def __init__(self):
            self.closed = False
        def close(self):
            self.closed = True
    with eng._DUCK_POOL_LOCK:
        eng._DUCK_POOL.clear()
    cons = [_DummyCon() for _ in range(10)]
    for i, c in enumerate(cons):
        eng._checkin_duckdb(f'snap_{i}.duckdb', c)
    # Checkout & empty oldest remaining bucket key should be deleted (not left as [])
    c2 = eng._checkout_duckdb('snap_2.duckdb')
    assert c2 is cons[2]
    with eng._DUCK_POOL_LOCK:
        assert 'snap_2.duckdb' not in eng._DUCK_POOL
    eng._checkin_duckdb('snap_2.duckdb', c2)
    with eng._DUCK_POOL_LOCK:
        assert len(eng._DUCK_POOL) <= 8
        closed_count = sum(1 for c in cons if c.closed)
        eng._DUCK_POOL.clear()
    assert closed_count >= 2
