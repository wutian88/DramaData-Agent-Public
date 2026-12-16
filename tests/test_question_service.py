from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agent import observability as obs
from agent.api import create_app
from agent.question_service import ActiveSessions


def test_claim_conflict_does_not_release_owner_and_failure_allows_retry():
    sessions = ActiveSessions()

    def enter(sid):
        with sessions.claim(sid):
            return sid

    with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(RuntimeError, match='interrupted'):
        with sessions.claim('a'):
            for _ in range(2):
                with pytest.raises(HTTPException) as exc:
                    pool.submit(enter, 'a').result(timeout=2)
                assert exc.value.status_code == 409
            assert pool.submit(enter, 'b').result(timeout=2) == 'b'
            raise RuntimeError('interrupted')
    assert enter('a') == 'a'
    for n in range(10000):
        enter(str(n))
    assert not sessions._active


def test_question_histogram_tracks_recovery_without_identifiers(tmp_path, monkeypatch):
    class Warehouse:
        storage = 'local'
        batch = None

        def current_batch(self):
            return self.batch

        def status(self):
            return {'batch_id': self.batch, 'data_as_of': '2026-01-14'}

    monkeypatch.delenv('STAGE2_APP_DSN', raising=False)
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setattr(obs, 'REGISTRY', obs.MetricsRegistry())
    warehouse = Warehouse()
    app = create_app(root=tmp_path, warehouse=warehouse, routing_enabled=True)
    headers = {'Authorization': 'Bearer demo-content'}
    with TestClient(app) as client:
        def send():
            return client.post('/ask', headers=headers, json={'question': '转人工处理'})

        assert send().status_code == 503
        warehouse.batch = 'synthetic'
        result = send()
        assert result.status_code == 200
    samples = obs.parse_prometheus(obs.REGISTRY.render())
    counts = {labels: value for (name, labels), value in samples.items()
              if name == 'dramadata_question_duration_seconds_count'}
    assert counts == {
        frozenset({('backend', 'sqlite'), ('persistence', outcome)}): 1
        for outcome in ('not_persisted', 'persisted')
    }


@pytest.mark.parametrize('value', [-1, 201])
def test_reject_invalid_queue_wait(value):
    from agent.question_service import QueryCapacity
    with pytest.raises(ValueError):
        QueryCapacity(1, value)


def test_queue_bounds_timeout_and_release(monkeypatch):
    from agent.question_service import QueryCapacity
    from threading import Event

    capacity = QueryCapacity(1, 200)
    assert capacity.acquire()
    entered = Event()
    original = capacity._slots.acquire

    def observe(**kwargs):
        if 'timeout' in kwargs:
            entered.set()
        return original(**kwargs)

    monkeypatch.setattr(capacity._slots, 'acquire', observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(capacity.acquire)
        assert entered.wait(2)
        assert not capacity.acquire()
        capacity.release()
        assert waiting.result(timeout=2)
    assert not capacity.acquire()
    capacity.release()
    assert capacity.acquire()
    capacity.release()
    immediate = QueryCapacity(1)
    assert immediate.acquire()
    assert not immediate.acquire()
    immediate.release()


def test_mock_non_routed_forwards_custom_knowledge_retriever(tmp_path, monkeypatch):
    """Task B: routing_enabled=False in mock mode forwards knowledge_retriever to ask() -> explain()."""
    import agent.knowledge.service as ks_mod

    class Warehouse:
        storage = 'local'

        def current_batch(self):
            return 'b-mock'

        def status(self):
            return {'batch_id': 'b-mock', 'data_as_of': '2026-01-14'}

        def read_snapshot(self):
            from contextlib import nullcontext
            return nullcontext(self)

    calls = {'custom': 0, 'default': 0}

    def custom_retriever(query, principal, k=5):
        calls['custom'] += 1
        return {'status': 'ok', 'chunks': [], 'index_id': 'idx-mock', 'degraded': [], 'rerank': None}

    class _DefaultSvc:
        def retrieve(self, *a, **kw):
            calls['default'] += 1
            return {'status': 'ok', 'chunks': [], 'index_id': 'idx-def', 'degraded': [], 'rerank': None}

    from contextlib import contextmanager

    @contextmanager
    def fake_borrow():
        yield _DefaultSvc()

    monkeypatch.delenv('STAGE2_APP_DSN', raising=False)
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setattr(ks_mod, 'borrow_configured_service', fake_borrow)
    app = create_app(
        root=tmp_path,
        warehouse=Warehouse(),
        routing_enabled=False,
        knowledge_retriever=custom_retriever,
    )
    with TestClient(app) as client:
        resp = client.post('/ask', headers={'Authorization': 'Bearer demo-content'}, json={'question': '日活怎么算'})
        assert resp.status_code == 200
    assert calls['custom'] == 1
    assert calls['default'] == 0
