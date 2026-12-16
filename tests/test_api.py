from fastapi.testclient import TestClient
import pytest

from agent.api import create_app
from warehouse.engine import Warehouse
from simulator.generate import generate_raw


@pytest.fixture
def setup(tmp_path):
    warehouse = Warehouse(tmp_path, storage='local')
    warehouse.build(profile='smoke', batch_id='good-one')
    with TestClient(create_app(root=tmp_path, storage='local')) as client:
        yield client, warehouse


def headers(role='admin'):
    return {'Authorization': f'Bearer demo-{role}'}


def test_auth_required_and_body_role_rejected(setup):
    client, _ = setup
    assert client.post('/ask', json={'question': '付费总额'}).status_code == 401
    assert client.post('/ask', headers=headers(), json={'question': '付费总额', 'role': 'admin'}).status_code == 422


def test_failed_publication_still_serves_old_data_through_ask(setup):
    client, warehouse = setup
    before = client.post('/ask', headers=headers(), json={'question': '付费总额'}).json()
    assert before['behavior'] == 'answer', before
    assert before['rows']==[{'value':1050.0}]
    old_batch = warehouse.current_batch()
    candidate = generate_raw(profile='smoke')
    changed = next(row for row in candidate['fact_order'] if row['status'] == 'paid' and row['dt'] >= before['plan']['start'])
    changed['amount_cents'] += 12345
    with pytest.raises(ValueError, match='quality gate failed.*injected_failure'):
        warehouse.build(raw=candidate, batch_id='bad-two', fail_quality=True)
    assert warehouse.current_batch() == old_batch
    after = client.post('/ask', headers=headers(), json={'question': '付费总额'}).json()
    assert after['behavior'] == 'answer', after
    assert after['rows'] == before['rows']
    assert after['data_as_of'] == before['data_as_of']
    assert after['published_batch'] == before['published_batch'] == old_batch
    # Positive control: candidate really changes the answer when it later passes quality.
    warehouse.build(raw=candidate, batch_id='good-three')
    promoted = client.post('/ask', headers=headers(), json={'question': '付费总额'}).json()
    assert promoted['rows']==[{'value':1173.45}]
    assert promoted['published_batch'] == 'good-three'


def test_sessions_and_traces_are_owned(setup):
    client, _ = setup
    result = client.post('/ask', headers=headers('finance'), json={'question': '付费总额'}).json()
    assert result['behavior'] == 'answer', result
    assert client.get('/trace/' + result['trace_id'], headers=headers('content')).status_code == 403
    assert client.get('/trace/' + result['trace_id'], headers=headers()).status_code == 200
    cross_owner = client.post('/ask', headers=headers('content'), json={'question': '那按渠道拆一下', 'session_id': result['session_id']})
    assert cross_owner.status_code == 403
    assert cross_owner.json()['error_code'] == 'SESSION_CONTEXT_FORBIDDEN'
    assert cross_owner.json()['detail'] == '该历史会话当前不可用'


def test_trace_survives_app_restart(setup, tmp_path):
    client, _ = setup
    result = client.post('/ask', headers=headers(), json={'question': '付费总额'}).json()
    with TestClient(create_app(root=tmp_path, storage='local')) as restarted:
        assert restarted.get('/trace/' + result['trace_id'], headers=headers()).status_code == 200


def test_catalog_filtered_and_health_no_secrets(setup):
    client, _ = setup
    response = client.get('/metrics', headers=headers('content'))
    assert response.status_code == 200
    assert 'gross_pay' not in str(response.json())
    assert 'demo-admin' not in client.get('/health').text


def test_frontend_403_session_forbidden_resets_and_leaks_nothing():
    """E2-3 任务 1：前端对 403 SESSION_CONTEXT_FORBIDDEN 的处置必须固定文案、清空会话、零泄露。"""
    from app.session_feedback import classify_ask_response

    payload = {
        'detail': '该历史会话当前不可用',
        'error_code': 'SESSION_CONTEXT_FORBIDDEN',
        'request_id': 'req-leak-7f3a',
        'trace_id': 'trace-leak-91c2',
        'owner': 'u-finance',
        'metric': 'arppu',
        'session_id': 'sess-secret-42',
    }
    decision = classify_ask_response(403, payload)
    assert decision['kind'] == 'session_forbidden'
    assert decision['message'] == '该历史会话当前不可用'
    assert decision['reset_session'] is True
    assert decision['result'] is None
    rendered = decision['message'] + decision['hint']
    for forbidden in ('req-leak-7f3a', 'trace-leak-91c2', 'u-finance', 'arppu', 'sess-secret-42',
                      'error_code', 'Traceback', 'session_id'):
        assert forbidden not in rendered


def test_frontend_non_200_and_success_classification_has_no_body_echo():
    """E2-3 任务 1：其他非 200 仅回状态码；200 原样透出响应体且不触发会话重置。"""
    from app.session_feedback import classify_ask_response

    generic = classify_ask_response(503, {'detail': '应用状态库不可用或请求执行失败'})
    assert generic['kind'] == 'http_error'
    assert generic['reset_session'] is False
    assert '503' in generic['message']
    assert '应用状态库' not in generic['message']

    ok = classify_ask_response(200, {'behavior': 'answer', 'session_id': 's-new'})
    assert ok['kind'] == 'ok'
    assert ok['reset_session'] is False
    assert ok['result']['session_id'] == 's-new'


def test_legacy_unenveloped_sqlite_archive_row_is_denied(tmp_path):
    """E2-3 任务 3：存量无 policy_version 信封的归档行默认 403，且归档文件字节零改动。"""
    import hashlib
    import json
    import sqlite3

    archive = tmp_path / 'service.sqlite'
    with sqlite3.connect(archive) as db:
        db.execute('CREATE TABLE traces (id text, owner text, payload text, created real)')
        db.executemany('INSERT INTO traces VALUES (?,?,?,?)', [
            ('legacy-allowed-metric', 'demo-content', json.dumps({
                'behavior': 'answer', 'metric': 'dau', 'rows': [{'value': 123}],
                'answer': 'private answer', 'sql': 'private SQL',
            }), 0),
            ('legacy-revoked-metric', 'demo-content', json.dumps({
                'behavior': 'answer', 'metric': 'arppu', 'answer': 'private answer',
            }), 0),
        ])
    before = hashlib.sha256(archive.read_bytes()).digest()
    assert before
    with TestClient(create_app(root=tmp_path, storage='local')) as client:
        baseline = hashlib.sha256(archive.read_bytes()).digest()
        owner = {'Authorization': 'Bearer demo-content'}
        other = {'Authorization': 'Bearer demo-ads'}
        for trace_id in ('legacy-allowed-metric', 'legacy-revoked-metric'):
            denied = client.get('/trace/' + trace_id, headers=owner)
            assert denied.status_code == 403, denied.text
            assert denied.json()['error_code'] == 'TRACE_FORBIDDEN'
            assert denied.json()['detail'] == '当前权限不允许访问该 Trace'
        assert client.get('/trace/legacy-allowed-metric', headers=other).status_code == 403
        assert hashlib.sha256(archive.read_bytes()).digest() == baseline
