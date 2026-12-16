import hashlib
import json
from fastapi.testclient import TestClient
from agent.api import create_app


class Warehouse:
    storage = 'local'

    def current_batch(self):
        return 'demo'

    def status(self):
        return {'batch_id': 'demo', 'data_as_of': '2026-01-14'}


def test_owned_history_restart_and_role_change(tmp_path, monkeypatch):
    monkeypatch.delenv('STAGE2_APP_DSN', raising=False)
    config = tmp_path / 'auth.json'
    monkeypatch.setenv('DRAMA_AUTH_CONFIG', str(config))

    def login(owner, role):
        config.write_text(json.dumps({'credentials': [{
            'sha256': hashlib.sha256(b'test').hexdigest(), 'user_id': owner, 'role': role
        }]}), encoding='utf8')
        return TestClient(create_app(root=tmp_path, warehouse=Warehouse(), routing_enabled=True))

    h = {'Authorization': 'Bearer test'}
    with login('first', 'finance') as c:
        assert c.get('/history').status_code == 401
        first = c.post('/ask', headers=h, json={'question': '转人工'}).json()
        assert '_history_scope' not in first
        sid = first['session_id']
        second = c.post('/ask', headers=h, json={'question': '转人工', 'session_id': sid}).json()
        assert second['session_id'] == sid
    with login('first', 'finance') as c:
        records = c.get('/history', headers=h).json()
        assert [item['trace_id'] for item in records] == [second['trace_id'], first['trace_id']]
        assert set(records[0]) == {'session_id', 'trace_id', 'metric', 'behavior', 'created'}
        assert c.get('/trace/' + first['trace_id'], headers=h).json() == first
    for owner, role in [('second', 'finance'), ('first', 'content')]:
        with login(owner, role) as c:
            assert c.get('/history', headers=h).json() == []
            assert c.get('/trace/' + first['trace_id'], headers=h).status_code == 403
