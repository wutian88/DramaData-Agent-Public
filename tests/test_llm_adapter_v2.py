"""Offline unit tests for Step 1: default-deny live switch and persistent budget gate."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
import urllib.error
import urllib.request

from fastapi.testclient import TestClient
import pytest

from agent.api import create_app
from agent.auth import Principal
from agent.engine import ask
from agent.experiments import ask_m20
from agent.llm import (
    BudgetStopped,
    CompatibleLLM,
    LLMHTTPError,
    LiveBudgetGate,
    LiveDisabledError,
    provider,
)
from eval.live_budget import BudgetGate
from warehouse.engine import Warehouse


def _ok_response(content='{}', total_tokens=15, reasoning_tokens=0, request_id='req-ok'):
    class Response:
        headers = {'x-request-id': request_id}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            body = {
                'id': 'cmpl-1',
                'choices': [{'finish_reason': 'stop', 'message': {'content': content}}],
                'usage': {
                    'prompt_tokens': max(0, total_tokens - 5),
                    'completion_tokens': min(5, total_tokens),
                    'total_tokens': total_tokens,
                    'completion_tokens_details': {'reasoning_tokens': reasoning_tokens}
                    if reasoning_tokens is not None
                    else {},
                },
            }
            return json.dumps(body).encode('utf-8')

    return Response()


@pytest.mark.parametrize('external', [True, False])
@pytest.mark.parametrize('reserved', [512, 1024])
def test_output_reservation_precedes_transport(monkeypatch, tmp_path, external, reserved):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    monkeypatch.setenv('LLM_MAX_TOKENS', '1024')
    sent = []

    def transport(request, timeout):
        sent.append(json.loads(request.data)['max_tokens'])
        return _ok_response()

    monkeypatch.setattr(urllib.request, 'urlopen', transport)
    path = tmp_path / 'budget.json'
    limits = dict(max_requests=1, max_tokens=3500, output_reservation=reserved)
    if external:
        gate = BudgetGate(CompatibleLLM(), path, **limits)
        client = gate
    else:
        gate = LiveBudgetGate(path, **limits)
        client = CompatibleLLM(budget_gate=gate)
    if reserved < 1024:
        with pytest.raises(BudgetStopped, match='output reservation'):
            client.generate('sample')
        assert not sent and not gate.state()['calls']
    else:
        client.generate('sample')
        assert sent == [1024] and len(gate.state()['calls']) == 1


def _base_env(monkeypatch, tmp_path):
    monkeypatch.setenv('LLM_API_KEY', 'secret-live-key-never-log')
    monkeypatch.setenv('LLM_MODEL', 'scripted-qwen')
    monkeypatch.setenv('LLM_MAX_TOKENS', '128')
    monkeypatch.setenv('LLM_BASE_URL', 'https://example.invalid/v1')
    monkeypatch.setenv('LLM_EVIDENCE_DIR', str(tmp_path / 'evidence'))
    monkeypatch.delenv('LLM_ALLOW_LIVE', raising=False)
    monkeypatch.delenv('LLM_BUDGET_LEDGER', raising=False)


@pytest.mark.parametrize('flag', [None, '', '0', 'false', 'true', 'yes'])
def test_default_deny_switch_blocks_before_transport(monkeypatch, tmp_path, flag):
    _base_env(monkeypatch, tmp_path)
    if flag is not None:
        monkeypatch.setenv('LLM_ALLOW_LIVE', flag)
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(tmp_path / 'ledger.json'))

    calls = 0

    def forbidden(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError('transport must never be reached when LLM_ALLOW_LIVE != 1')

    monkeypatch.setattr(urllib.request, 'urlopen', forbidden)
    with pytest.raises(LiveDisabledError):
        CompatibleLLM().generate('hello')
    assert calls == 0
    assert not (tmp_path / 'ledger.json').exists()
    assert not list((tmp_path / 'evidence').glob('*.json'))


def test_missing_budget_ledger_blocks_even_when_live_allowed(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')

    def forbidden(*args, **kwargs):
        raise AssertionError('transport must not be reached without a budget ledger')

    monkeypatch.setattr(urllib.request, 'urlopen', forbidden)
    with pytest.raises(BudgetStopped, match='budget ledger'):
        CompatibleLLM().generate('hello')


def test_all_callers_covered_by_default_deny_switch(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('LLM_MODE', 'live')
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(tmp_path / 'ledger.json'))

    calls = 0

    def forbidden(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError('must not reach transport')

    monkeypatch.setattr(urllib.request, 'urlopen', forbidden)

    warehouse = Warehouse(tmp_path / 'wh', storage='local')
    warehouse.build()

    # 1) agent.engine.ask
    res_engine = ask('最近7天DAU', Principal('u', 'admin'), warehouse, mode='live')
    assert res_engine['behavior'] == 'error'
    assert res_engine['behavior_source'] == 'infrastructure_error'
    assert any(t.get('step') == 'llm_error' and t.get('error') == 'LiveDisabledError' for t in res_engine['trace'])

    # 2) agent.experiments.ask_m20
    res_m20 = ask_m20('最近7天DAU', Principal('u', 'admin'), warehouse, variant='B_model')
    assert res_m20['behavior'] == 'error'
    assert res_m20['error_category'] == 'model_request_failed'
    assert any(t.get('error') == 'LiveDisabledError' for t in res_m20['trace'])

    # 3) eval.live_budget.BudgetGate wrapping CompatibleLLM
    gate = BudgetGate(CompatibleLLM(), tmp_path / 'm20_ledger.json', max_requests=5, max_tokens=5000)
    with pytest.raises(LiveDisabledError):
        gate.generate('hello')

    # 4) FastAPI /health and /ask
    app = create_app(root=tmp_path / 'wh', storage='local')
    client = TestClient(app)
    health = client.get('/health').json()
    assert health['mode'] == 'live'
    assert health['live_allowed'] is False
    resp = client.post('/ask', json={'question': '最近7天DAU'}, headers={'Authorization': 'Bearer demo-admin'})
    assert resp.status_code == 200
    assert resp.json()['behavior'] == 'error'
    assert resp.json()['behavior_source'] == 'infrastructure_error'
    assert calls == 0


def test_timeout_and_http_429_halt_with_zero_retries(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    ledger_timeout = tmp_path / 'timeout_ledger.json'
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(ledger_timeout))

    attempts = 0

    def timeout_transport(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise TimeoutError('socket timed out')

    monkeypatch.setattr(urllib.request, 'urlopen', timeout_transport)
    llm = CompatibleLLM()
    with pytest.raises(RuntimeError, match='TimeoutError'):
        llm.generate('private prompt timeout')
    assert attempts == 1  # zero automatic retries
    with pytest.raises(BudgetStopped, match='Unknown or pending'):
        llm.generate('second attempt must be blocked')
    assert attempts == 1
    state = json.loads(ledger_timeout.read_text(encoding='utf-8'))
    assert len(state['calls']) == 1 and state['calls'][0]['status'] == 'unknown'
    raw = ledger_timeout.read_text(encoding='utf-8')
    assert 'secret-live-key-never-log' not in raw and 'private prompt timeout' not in raw

    # HTTP 429 also records unknown usage, zero retries, and halts next call.
    ledger_429 = tmp_path / 'rate_ledger.json'
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(ledger_429))
    attempts_429 = 0

    def rate_limit_transport(request, timeout):
        nonlocal attempts_429
        attempts_429 += 1
        raise urllib.error.HTTPError(
            request.full_url, 429, 'Too Many Requests', {'x-request-id': 'req-429'}, io.BytesIO(b'rate body')
        )

    monkeypatch.setattr(urllib.request, 'urlopen', rate_limit_transport)
    llm2 = CompatibleLLM()
    with pytest.raises(LLMHTTPError) as exc:
        llm2.generate('hello 429')
    assert exc.value.status_code == 429 and exc.value.request_id == 'req-429'
    assert attempts_429 == 1
    with pytest.raises(BudgetStopped):
        llm2.generate('blocked after 429')
    assert attempts_429 == 1
    state_429 = json.loads(ledger_429.read_text(encoding='utf-8'))
    assert state_429['calls'][0]['status'] == 'unknown'
    assert state_429['calls'][0]['status_code'] == 429


def test_missing_usage_and_unverified_thinking_halt_subsequent_calls(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    ledger = tmp_path / 'missing_usage.json'
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(ledger))

    class NoUsageResponse:
        headers = {'x-request-id': 'req-nousage'}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            return json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': 'ok'}}]}).encode()

    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: NoUsageResponse())
    llm = CompatibleLLM()
    llm.generate('first')
    with pytest.raises(BudgetStopped):
        llm.generate('second')
    assert json.loads(ledger.read_text(encoding='utf-8'))['calls'][0]['error_type'] == 'MissingUsage'

    # Unverified enable_thinking=false halts next call.
    ledger2 = tmp_path / 'thinking.json'
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(ledger2))
    monkeypatch.setenv('LLM_ENABLE_THINKING', 'false')
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: _ok_response(reasoning_tokens=None))
    llm_t = CompatibleLLM()
    llm_t.generate('first')
    with pytest.raises(BudgetStopped, match='thinking_disabled_not_verified'):
        llm_t.generate('second')


def test_ledger_tamper_and_caps_enforced(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    ledger = tmp_path / 'caps.json'
    gate = LiveBudgetGate(ledger, max_requests=2, max_tokens=2000, output_reservation=128)
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: _ok_response(total_tokens=20))

    llm = provider('live', budget_gate=gate)
    llm.generate('one')
    llm.generate('two')
    assert gate.state()['known_tokens'] == 40
    with pytest.raises(BudgetStopped, match='request cap'):
        llm.generate('three')

    # Changing configured cap against existing ledger fails closed.
    tampered_gate = LiveBudgetGate(ledger, max_requests=5, max_tokens=2000, output_reservation=128)
    with pytest.raises(BudgetStopped, match='silently changed'):
        provider('live', budget_gate=tampered_gate).generate('four')

    # Tampering known_tokens on disk fails closed.
    data = json.loads(ledger.read_text(encoding='utf-8'))
    data['known_tokens'] = 0
    ledger.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(BudgetStopped, match='integrity mismatch'):
        llm.generate('five')


def test_concurrent_calls_respect_portalocker_and_request_cap(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    ledger = tmp_path / 'concurrent.json'
    gate = LiveBudgetGate(ledger, max_requests=2, max_tokens=10000, output_reservation=128)
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: _ok_response(total_tokens=12))

    def worker(i):
        llm = provider('live', budget_gate=gate)
        try:
            llm.generate(f'prompt-{i}')
            return 'ok'
        except BudgetStopped:
            return 'stopped'

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(worker, range(6)))

    assert outcomes.count('ok') == 2
    assert outcomes.count('stopped') == 4
    state = gate.state()
    assert len(state['calls']) == 2
    assert state['known_tokens'] == 24


def test_external_m20_budget_gate_does_not_double_charge(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: _ok_response(total_tokens=30))

    m20_ledger = tmp_path / 'm20.json'
    gate = BudgetGate(CompatibleLLM(), m20_ledger, max_requests=2, max_tokens=5000, output_reservation=128)
    res = gate.generate('hello m20')
    assert res['usage']['total_tokens'] == 30
    assert len(gate.state()['calls']) == 1
    assert gate.state()['known_tokens'] == 30


def test_ledger_sanitizes_endpoint_userinfo_and_query(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    monkeypatch.setenv('LLM_BASE_URL', 'https://alice:top-secret-pass@example.invalid/v1?api_key=leak-param#frag')
    ledger = tmp_path / 'sanitized.json'
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(ledger))
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: _ok_response(total_tokens=11))

    CompatibleLLM().generate('hello')
    raw = ledger.read_text(encoding='utf-8')
    for forbidden in ('alice', 'top-secret-pass', 'leak-param', 'frag'):
        assert forbidden not in raw
    state = json.loads(raw)
    assert state['calls'][0]['endpoint'] == 'https://example.invalid/v1'


def test_optional_missing_reasoning_tokens_still_halts_on_positive_reasoning(monkeypatch, tmp_path):
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    monkeypatch.setenv('LLM_ENABLE_THINKING', 'false')

    ledger = tmp_path / 'opt_reasoning.json'
    gate = LiveBudgetGate(ledger, max_requests=5, max_tokens=10000, output_reservation=128, require_zero_reasoning=False)

    # Omitted reasoning_tokens (None) is allowed when require_zero_reasoning=False.
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: _ok_response(reasoning_tokens=None))
    llm = provider('live', budget_gate=gate)
    llm.generate('first')
    assert gate.state().get('halt_reason') is None

    # Explicit positive reasoning_tokens still halts subsequent calls.
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: _ok_response(reasoning_tokens=3))
    llm.generate('second')
    assert gate.state().get('halt_reason') == 'thinking_disabled_not_verified'
    with pytest.raises(BudgetStopped, match='thinking_disabled_not_verified'):
        llm.generate('third')
