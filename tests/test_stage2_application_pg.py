"""Optional end-to-end tests against the isolated stage 2 application database."""
from datetime import datetime, timezone
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from agent.api import create_app
from agent.application_state import PgApplicationState, SessionBusy
from agent.auth import Principal


pytestmark = pytest.mark.skipif(not os.getenv('STAGE2_APP_DSN'), reason='requires isolated stage 2 database')


class PublishedWarehouse:
    storage = 'local'

    def current_batch(self):
        return 'test-snapshot'

    def status(self):
        return {'batch_id': self.current_batch(), 'data_as_of': '2026-01-14'}


def test_pg_handoff_trace_and_idempotency(tmp_path):
    app = create_app(root=tmp_path, warehouse=PublishedWarehouse(), routing_enabled=True)
    headers = {'Authorization': 'Bearer demo-content', 'Idempotency-Key': uuid.uuid4().hex}
    body = {'question': '转人工处理'}
    with TestClient(app) as client:
        first = client.post('/ask', json=body, headers=headers)
        assert first.status_code == 200, first.text
        record = first.json()
        assert record['behavior'] == 'hitl', record
        assert client.get('/trace/' + record['trace_id'], headers=headers).json() == record
        assert client.get('/hitl/' + record['case_id'], headers=headers).status_code == 200
        other = {'Authorization': 'Bearer demo-ads'}
        assert client.get('/hitl/' + record['case_id'], headers=other).status_code == 403
        second = client.post('/ask', json=body, headers=headers).json()
        assert second['case_id'] == record['case_id']
        assert second['deduplicated'] is True
    assert not (tmp_path / 'service.sqlite').exists()


def test_pg_running_state_and_terminal_write_are_conditional():
    state = PgApplicationState(os.environ['STAGE2_APP_DSN'])
    sid, tid = uuid.uuid4().hex, uuid.uuid4().hex
    now = datetime.now(timezone.utc).timestamp()
    try:
        state.begin(tid, sid, 'user', now)
        with pytest.raises(SessionBusy):
            state.begin(uuid.uuid4().hex, sid, 'user', now)
        state.finish(tid, sid, 'user', {'result': 'stable'}, status='succeeded')
        with pytest.raises(RuntimeError, match='running state'):
            state.finish(tid, sid, 'user', {'result': 'late'}, status='failed')
        assert state.get_trace(tid)['payload']['result'] == {'result': 'stable'}
        metric_case, _ = state.create_or_get(
            Principal('person', 'finance'), reason_code='explicit_user_handoff', route='hitl', metric='arppu',
        )
        with pytest.raises(PermissionError):
            state.get_case(metric_case['case_id'], Principal('person', 'content'))
    finally:
        state.close()



def test_sqlite_archive_is_read_only_and_checks_current_access(tmp_path):
    import hashlib
    import json
    import sqlite3

    archive = tmp_path / 'service.sqlite'
    with sqlite3.connect(archive) as db:
        db.execute('CREATE TABLE traces (id text, owner text, payload text, created real)')
        db.executemany('INSERT INTO traces VALUES (?,?,?,?)', [
            ('allowed-archive', 'demo-content', json.dumps({
                'behavior': 'answer', 'metric': 'dau', 'rows': [{'value': 123}],
                'answer': 'private answer', 'sql': 'private SQL',
            }), 0),
            ('revoked-archive', 'demo-content', json.dumps({
                'behavior': 'answer', 'metric': 'arppu', 'answer': 'private answer',
            }), 0),
        ])
    before = hashlib.sha256(archive.read_bytes()).digest()
    with TestClient(create_app(root=tmp_path, warehouse=PublishedWarehouse(), routing_enabled=True)) as client:
        owner = {'Authorization': 'Bearer demo-content'}
        other = {'Authorization': 'Bearer demo-ads'}
        result = client.get('/trace/allowed-archive', headers=owner)
        # E2-2A 决策 P2（2026-12-08）：无 policy_version 信封的旧 SQLite 归档记录默认 fail-closed 返回 403，不回填兼容。
        assert result.status_code == 403
        assert result.json()['error_code'] == 'TRACE_FORBIDDEN'
        other_result = client.get('/trace/allowed-archive', headers=other)
        assert other_result.status_code == 403
        assert other_result.json()['error_code'] == 'TRACE_FORBIDDEN'
        revoked_result = client.get('/trace/revoked-archive', headers=owner)
        assert revoked_result.status_code == 403
        assert revoked_result.json()['error_code'] == 'TRACE_FORBIDDEN'
        missing = client.post('/ask', headers=owner, json={'question': '那按渠道', 'session_id': 'legacy'})
        assert missing.status_code == 404
        assert missing.json()['detail'].endswith('不支持续问')
    assert hashlib.sha256(archive.read_bytes()).digest() == before


@pytest.mark.skipif(not os.getenv('KNOWLEDGE_STAGE2_QDRANT_URL'), reason='requires isolated stage 2 Qdrant')
def test_six_ask_routes_use_separate_application_db_and_versioned_qdrant(tmp_path):
    from pathlib import Path

    from agent.knowledge.backends import create_store
    from agent.knowledge.service import KnowledgeService
    from warehouse.engine import Warehouse

    warehouse = Warehouse(tmp_path / 'warehouse', storage='local')
    warehouse.build(profile='smoke', batch_id='stage2-six-routes')
    store = create_store('fake', tmp_path / 'knowledge', Path(__file__).resolve().parents[1])
    published = store.build()
    with KnowledgeService(store, stage2_policy=True) as knowledge:
        app = create_app(root=tmp_path, warehouse=warehouse, routing_enabled=True, knowledge_retriever=knowledge.retrieve)
        with TestClient(app) as client:
            for question, route, behavior in (
                ('2026-01-01 日活', 'workflow', 'answer'),
                ('日活怎么算', 'rag', 'answer'),
                ('2026-01-01 日活数值和口径', 'combined', 'answer'),
                ('日活', 'clarify', 'clarify'),
                ('2026-01-01 日活和arppu', 'refuse', 'refuse'),
                ('转人工处理', 'hitl', 'hitl'),
            ):
                response = client.post('/ask', headers={'Authorization': 'Bearer demo-content'},
                                       json={'question': question})
                assert response.status_code == 200, response.text
                result = response.json()
                assert (result['route'], result['behavior']) == (route, behavior), result
                if route in {'rag', 'combined'}:
                    assert result['citations']
                    assert all(citation['index_id'] == published for citation in result['citations'])
    assert not (tmp_path / 'service.sqlite').exists()



@pytest.mark.skipif(not os.getenv('KNOWLEDGE_STAGE2_QDRANT_URL'), reason='requires isolated stage 2 Qdrant')
def test_joint_publish_preserves_pointer_and_refuses_corrupt_remote_collection(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from contextlib import closing
    from qdrant_client import QdrantClient, models

    from agent.knowledge.backends import create_store
    from agent.knowledge.service import KnowledgeService
    from agent.knowledge.vector import qdrant_http_options, stage2_collection, stage2_qdrant_options

    store = create_store('fake', tmp_path / 'knowledge', Path(__file__).resolve().parents[1])
    store.config['chunk_size'] = 408
    first = store.build()
    store.config['chunk_size'] = 404
    _, _, subsequent = store.identity()
    http_options = qdrant_http_options(**stage2_qdrant_options(store.qdrant))
    with closing(QdrantClient(**http_options)) as vector:
        vector.create_collection(
            stage2_collection(subsequent), vectors_config=models.VectorParams(size=4, distance=models.Distance.COSINE),
        )
        with pytest.raises(ValueError, match='parameters mismatch'):
            store.build()
        assert json.loads(store._read_pointer())['index_id'] == first
        store.config['chunk_size'] = 408
        with KnowledgeService(store, stage2_policy=True) as service:
            principal = Principal('u', 'content')
            assert service.retrieve('日活怎么算', principal)['chunks']
            with monkeypatch.context() as patch:
                patch.setattr(store, '_read_pointer', lambda: None)
                blocked = service.retrieve('日活怎么算', principal)
                assert blocked['degraded'] == ['active_pointer_unavailable']
                assert blocked['chunks'] == []
            vector.upsert(
                stage2_collection(first),
                points=[models.PointStruct(id=str(uuid.uuid4()), vector=[0.0] * store.embedder.dimensions)],
                wait=True,
            )
            blocked = service.retrieve('日活怎么算', principal)
            assert blocked['degraded'] == ['vector_integrity_unverified']
            assert blocked['chunks'] == []
        with pytest.raises(ValueError, match='integrity mismatch'):
            store.rollback(first)



def test_entry_write_failure_prevents_business_dispatch(tmp_path, monkeypatch):
    class CountingWarehouse(PublishedWarehouse):
        def current_batch(self):
            pytest.fail('warehouse reached before running record was committed')

    state = PgApplicationState(os.environ['STAGE2_APP_DSN'])

    def begin_fails(*args, **kwargs):
        raise RuntimeError('application write unavailable')

    monkeypatch.setattr(state, 'begin', begin_fails)
    try:
        app = create_app(root=tmp_path, warehouse=CountingWarehouse(),
                         routing_enabled=True, application_state=state)
        with TestClient(app) as client:
            response = client.post('/ask', headers={'Authorization': 'Bearer demo-content'},
                                   json={'question': '2026-01-01 日活'})
            assert response.status_code == 503
    finally:
        state.close()


def test_terminal_write_failure_never_reports_success(tmp_path, monkeypatch):
    state = PgApplicationState(os.environ['STAGE2_APP_DSN'])

    def finish_fails(*args, **kwargs):
        raise RuntimeError('terminal write unavailable')

    monkeypatch.setattr(state, 'finish', finish_fails)
    try:
        app = create_app(root=tmp_path, warehouse=PublishedWarehouse(),
                         routing_enabled=True, application_state=state)
        with TestClient(app) as client:
            response = client.post('/ask', headers={'Authorization': 'Bearer demo-content'},
                                   json={'question': '转人工处理'})
            assert response.status_code == 503
            assert response.json()['detail'] == '请求结果的持久化状态未知'
    finally:
        state.close()



def test_cutover_and_rollback_keep_each_application_write_in_its_own_store(tmp_path, monkeypatch):
    import hashlib
    import sqlite3

    from warehouse.engine import Warehouse

    dsn = os.environ['STAGE2_APP_DSN']
    warehouse = Warehouse(tmp_path / 'warehouse', storage='local')
    warehouse.build(profile='smoke', batch_id='stage2-rollback')
    app_root = tmp_path / 'state'
    archive = app_root / 'service.sqlite'
    headers = {'Authorization': 'Bearer demo-content'}
    question = {'question': '2026-01-01 日活'}

    def open_app():
        return TestClient(create_app(root=app_root, warehouse=warehouse, routing_enabled=True))

    monkeypatch.delenv('STAGE2_APP_DSN')
    with open_app() as legacy:
        old = legacy.post('/ask', headers=headers, json=question).json()
        assert old['behavior'] == 'answer'
    archived_before = hashlib.sha256(archive.read_bytes()).digest()

    monkeypatch.setenv('STAGE2_APP_DSN', dsn)
    with open_app() as cutover:
        current = cutover.post('/ask', headers=headers, json=question).json()
        assert current['behavior'] == 'answer'
        assert cutover.get('/trace/' + old['trace_id'], headers=headers).json()['source'] == 'sqlite_archive'
    assert hashlib.sha256(archive.read_bytes()).digest() == archived_before

    monkeypatch.setenv('STAGE2_SQLITE_ROLLBACK', '1')
    with pytest.raises(ValueError, match='PostgreSQL application store'):
        open_app()
    monkeypatch.delenv('STAGE2_APP_DSN')
    with open_app() as rollback:
        assert rollback.get('/trace/' + current['trace_id'], headers=headers).status_code == 404
        paused = rollback.post('/ask', headers=headers, json={'question': '转人工处理'}).json()
        assert paused['error_category'] == 'hitl_paused'
        rolled = rollback.post('/ask', headers=headers, json=question).json()
        assert rolled['behavior'] == 'answer'
        auth = {'Authorization': 'Bearer demo-ads'}
        assert rollback.get('/trace/' + rolled['trace_id'], headers=auth).status_code == 403
    with sqlite3.connect(archive.resolve().as_uri() + '?mode=ro', uri=True) as db:
        assert db.execute('SELECT count(*) FROM hitl_cases').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM traces WHERE id=?', (current['trace_id'],)).fetchone()[0] == 0

    archived_after = hashlib.sha256(archive.read_bytes()).digest()
    monkeypatch.delenv('STAGE2_SQLITE_ROLLBACK')
    monkeypatch.setenv('STAGE2_APP_DSN', dsn)
    with open_app() as resumed:
        assert resumed.get('/trace/' + current['trace_id'], headers=headers).json() == current
        live_session = resumed.post('/ask', headers=headers,
                                    json={**question, 'session_id': current['session_id']})
        assert live_session.status_code == 200, live_session.text
        assert live_session.json()['behavior'] == 'answer'
        summary = resumed.get('/trace/' + rolled['trace_id'], headers=headers).json()
        assert summary['source'] == 'sqlite_archive'
        continuation = resumed.post('/ask', headers=headers,
                                   json={'question': '那按渠道', 'session_id': rolled['session_id']})
        assert continuation.status_code == 404
    assert hashlib.sha256(archive.read_bytes()).digest() == archived_after


def test_application_pool_saturation_is_bounded_and_recovers(tmp_path):
    from contextlib import ExitStack
    from time import monotonic

    class NoDispatch(PublishedWarehouse):
        def current_batch(self):
            pytest.fail('warehouse reached with a saturated pool')

    state = PgApplicationState(os.environ['STAGE2_APP_DSN'])
    try:
        with TestClient(create_app(root=tmp_path, warehouse=NoDispatch(), application_state=state)) as client:
            with ExitStack() as borrowed:
                for _ in range(4):
                    borrowed.enter_context(state._pool.connection())
                start = monotonic()
                response = client.post('/ask', headers={'Authorization': 'Bearer demo-content'},
                                       json={'question': '2026-01-01 日活'})
                assert response.status_code == 503
                assert monotonic() - start < 6
            assert state.get_trace('missing-after-pool-release') is None
    finally:
        state.close()


def test_runtime_role_cannot_modify_schema_or_persisted_traces():
    from psycopg import connect
    from psycopg.errors import InsufficientPrivilege

    with connect(os.environ['STAGE2_APP_DSN'], autocommit=True) as db:
        assert db.execute('SELECT current_user').fetchone()[0] == 'drama_app_test'
        for statement in (
            'CREATE TABLE app_state.runtime_must_not_create (id int)',
            'CREATE TEMP TABLE runtime_must_not_create (id int)',
            'DELETE FROM app_state.requests WHERE FALSE',
            'UPDATE app_state.traces SET payload=payload WHERE FALSE',
            'SELECT * FROM app_state.hitl_events',
        ):
            with pytest.raises(InsufficientPrivilege):
                db.execute(statement)


def test_claim_returns_current_plan_and_can_reclaim_expired_request():
    state = PgApplicationState(os.environ['STAGE2_APP_DSN'])
    sid = uuid.uuid4().hex
    now = datetime.now(timezone.utc).timestamp()
    first, abandoned, resumed = (uuid.uuid4().hex for _ in range(3))
    try:
        assert state.begin(first, sid, 'owner', now) == {}
        state.finish(first, sid, 'owner', {}, status='succeeded', plan={'metric': 'dau'})
        assert state.begin(abandoned, sid, 'owner', now) == {'metric': 'dau'}
        with pytest.raises(SessionBusy):
            state.begin(uuid.uuid4().hex, sid, 'owner', now)
        assert state.begin(resumed, sid, 'owner', now + 301) == {'metric': 'dau'}
        with pytest.raises(RuntimeError):
            state.finish(abandoned, sid, 'owner', {}, status='failed')
        state.finish(resumed, sid, 'owner', {}, status='succeeded')
    finally:
        state.close()


def test_non_demo_startup_and_trace_after_restart(tmp_path, monkeypatch):
    import hashlib
    import json
    import secrets

    token = secrets.token_urlsafe(32)
    config = tmp_path / 'auth.json'
    config.write_text(json.dumps({'credentials': [{
        'sha256': hashlib.sha256(token.encode()).hexdigest(),
        'user_id': 'staging-reader', 'role': 'content',
    }]}), encoding='utf8')
    monkeypatch.setenv('DRAMA_AUTH_CONFIG', str(config))
    for flag in ('ALLOW_DEMO_AUTH', 'LLM_ALLOW_LIVE', 'KNOWLEDGE_ALLOW_GEMINI', 'KNOWLEDGE_ALLOW_PAID'):
        monkeypatch.setenv(flag, '0')
    monkeypatch.setenv('LLM_MODE', 'mock')
    headers = {'Authorization': 'Bearer ' + token}
    payload = {'question': '转人工处理'}

    def startup():
        return TestClient(create_app(root=tmp_path, warehouse=PublishedWarehouse(), routing_enabled=True))

    with startup() as client:
        health = client.get('/health').json()
        assert health['mode'] == 'mock' and health['live_allowed'] is False
        assert client.get('/ops/metrics').status_code == 403
        assert client.post('/ask', json=payload).status_code == 401
        demo = {'Authorization': 'Bearer demo-content'}
        assert client.post('/ask', json=payload, headers=demo).status_code == 401
        response = client.post('/ask', json=payload, headers=headers)
        assert response.status_code == 200
        record = response.json()
        assert record['route'] == 'hitl'
    with startup() as client:
        listed = client.get('/history', headers=headers).json()
        assert any(item['trace_id'] == record['trace_id'] for item in listed)
        assert client.get('/history').status_code == 401
        assert client.get('/trace/' + record['trace_id'], headers=headers).json() == record
    assert not (tmp_path / 'service.sqlite').exists()


def test_next_begin_recovers_expired_request_in_same_session():
    from psycopg import connect

    dsn = os.environ['STAGE2_APP_DSN']
    state = PgApplicationState(dsn)
    owner = 'lease-regression'
    sid, old_id, new_id = (uuid.uuid4().hex for _ in range(3))
    now = int(datetime.now(timezone.utc).timestamp()) - 301

    def request(db, request_id):
        return db.execute(
            'SELECT status, completed_at FROM app_state.requests WHERE id=%s',
            (request_id,),
        ).fetchone()

    try:
        state.begin(old_id, sid, owner, now)
        with connect(dsn, autocommit=True) as db:
            assert request(db, old_id) == ('running', None)
            with pytest.raises(SessionBusy):
                state.begin(new_id, sid, owner, now + 299)
            assert request(db, old_id) == ('running', None)
            assert request(db, new_id) is None

            state.begin(new_id, sid, owner, now + 300)
            assert request(db, old_id) == (
                'outcome_unknown', datetime.fromtimestamp(now + 300, timezone.utc)
            )
            assert request(db, new_id) == ('running', None)
            state.finish(
                new_id, sid, owner, {'result': 'lease regression'}, status='succeeded',
            )
            assert request(db, new_id)[0] == 'succeeded'
    finally:
        state.close()
