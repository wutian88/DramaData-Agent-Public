import json
from types import SimpleNamespace

import pytest

from agent.knowledge import gemini, gemini_history


@pytest.fixture
def history(tmp_path, monkeypatch):
    records = [None] * 3
    pins = {}
    for index, items, requests, field in (
        (3, 6545, 620, 'new_limits'),
        (4, 8255, 177, 'effective_limits'),
        (5, 8355, 178, 'effective_limits'),
    ):
        approval = {'approved': True, 'fixture_extension': index}
        record = {
            field: dict(max_requests=requests, max_input_items=items, max_input_tokens=items * 2048),
            'approval': approval, 'approval_sha256': gemini.digest(approval),
        }
        records.append(record)
        pins[index] = (field, gemini.digest(record))
    monkeypatch.setattr(gemini_history, '_EXTENSIONS', pins)
    payload = {'limits': {'query_channel_schema': 3}, 'budget_extensions': records}
    path = tmp_path / 'history.json'
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path, payload


@pytest.mark.parametrize('extension,items,requests', [(3, 6545, 620), (4, 8255, 177), (5, 8355, 178)])
def test_history_accepts_recorded_boundary_without_writing(history, extension, items, requests):
    path, _ = history
    before = path.read_bytes()
    usage = dict(requests=requests, quota_units=items, known_tokens=1, reserved_unknown_tokens=items * 2048 - 1)
    assert gemini_history.historical_limits(path, extension, usage=usage) == dict(
        max_requests=requests, max_input_items=items, max_input_tokens=items * 2048,
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize('field', ['requests', 'quota_units', 'known_tokens'])
def test_history_rejects_usage_above_extension(history, field):
    path, _ = history
    usage = dict(requests=177, quota_units=8255, known_tokens=1, reserved_unknown_tokens=8255 * 2048 - 1)
    usage[field] += 1
    with pytest.raises(ValueError, match='exceeds'):
        gemini_history.historical_limits(path, 4, usage=usage)


@pytest.mark.parametrize('schema', [True, 4, '3'])
def test_history_rejects_unknown_query_channel_schema(history, schema):
    path, payload = history
    payload['limits']['query_channel_schema'] = schema
    path.write_text(json.dumps(payload), encoding='utf-8')
    with pytest.raises(ValueError, match='schema'):
        gemini_history.historical_limits(path, 5, usage={})


def test_history_rejects_modified_extension_record(history):
    path, payload = history
    payload['budget_extensions'][5]['effective_limits']['max_requests'] += 1
    path.write_text(json.dumps(payload), encoding='utf-8')
    with pytest.raises(ValueError, match='approval'):
        gemini_history.historical_limits(path, 5, usage={})


def test_online_loader_still_checks_exact_limits_and_authorization(tmp_path):
    limits = dict(max_requests=620, max_input_items=6145, max_input_tokens=12584960)
    assert gemini.LIMITS == limits
    gate = SimpleNamespace(config={}, ledger_path=tmp_path / 'online.json')
    payload = dict(config_sha256=gemini.digest(gate.config), limits=limits)
    for candidate in (dict(limits, query_channel_schema=3),
                      dict(limits, max_input_items=8355, max_input_tokens=17111040)):
        gate.ledger_path.write_text(json.dumps(dict(payload, limits=candidate)), encoding='utf-8')
        with pytest.raises(RuntimeError, match='configuration mismatch'):
            gemini.GeminiEmbedding._ledger(gate)
    gate.ledger_path.write_text(json.dumps(payload), encoding='utf-8')
    with pytest.raises(RuntimeError, match='scope not activated'):
        gemini.GeminiEmbedding._ledger(gate)
    hashes = []
    manifest = {'scope': {'ordered_unique_text_hashes_sha256': gemini.digest(hashes)}}
    payload.update(full_authorization=dict(manifest=manifest, sha256=gemini.digest(manifest), text_hashes=hashes),
                   requests=0, quota_units=0, known_tokens=0, reserved_unknown_tokens=0, events=[])
    gate.ledger_path.write_text(json.dumps(payload), encoding='utf-8')
    assert gemini.GeminiEmbedding._ledger(gate) == payload
