import pytest
from agent import observability as obs


def test_stages(monkeypatch):
    events = []
    registry = obs.MetricsRegistry()
    monkeypatch.setattr(obs, 'REGISTRY', registry)
    monkeypatch.setattr(obs, 'log_event', lambda event, **kw: events.append(kw))

    @obs.timed_stage('database')
    def slow():
        raise TimeoutError('sensitive')

    token = obs.bind_request_id(obs.new_request_id())
    try:
        with pytest.raises(TimeoutError):
            slow()
        obs.record_llm_call('ok', .12, {'prompt_tokens': 20, 'completion_tokens': 4, 'text': 'sensitive'})
        assert events[0]['outcome'] == 'timeout'
        assert events[1]['input_units'] == 20
        assert 'sensitive' not in str(events)
        assert 'dramadata_stage_duration_seconds_count' in registry.render()
        assert 'dramadata_llm_tokens_total' in registry.render()
    finally:
        obs.reset_request_id(token)


def test_observe_ignores_nan_and_negative():
    registry = obs.MetricsRegistry()
    registry.observe('dramadata_stage_duration_seconds', float('nan'), (('stage', 'rag'), ('outcome', 'ok')))
    registry.observe('dramadata_stage_duration_seconds', -0.5, (('stage', 'rag'), ('outcome', 'ok')))
    registry.observe('dramadata_stage_duration_seconds', float('inf'), (('stage', 'rag'), ('outcome', 'ok')))
    assert 'dramadata_stage_duration_seconds' not in registry.render()


def test_observability_failure_in_finally_does_not_mask_response(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from agent.api import create_app

    app = create_app(tmp_path, storage='local')
    monkeypatch.setattr(obs, 'log_event', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk full')))

    with TestClient(app) as client:
        resp = client.get('/health')
        assert resp.status_code == 200
        assert obs.current_request_id() is None
