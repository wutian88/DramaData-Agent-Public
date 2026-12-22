import io
import json
import subprocess
import time
import urllib.error
from pathlib import Path

import pytest

from agent import observability as obs
from agent.auth import Principal, policy_version
from agent.engine import ask, execute_planned_metric
from metrics.catalog import catalog_version
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.service import KnowledgeService
from agent.knowledge.store import IndexStore
from agent.knowledge.vector import UnavailableVectors
from agent.llm import CompatibleLLM, LLMHTTPError
from agent.llm.budget import BudgetStopped, LiveBudgetGate
from warehouse.engine import Warehouse
from warehouse.spark_backend import _run as spark_run


ADMIN = Principal(user_id='u-admin', role='admin')
CONTENT = Principal(user_id='u-content', role='content')


class _FakeHTTPResponse:
    def __init__(self, payload, headers=None):
        self._data = json.dumps(payload).encode('utf-8')
        self.headers = headers or {'x-request-id': 'req-ok-1'}
        self.status = 200
        self.code = 200

    def read(self, _n=-1):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _setup_live_env(monkeypatch, tmp_path, retries='0'):
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    monkeypatch.setenv('LLM_API_KEY', 'test-key')
    monkeypatch.setenv('LLM_MODEL', 'test-model')
    monkeypatch.setenv('LLM_BASE_URL', 'https://mock.local/v1')
    monkeypatch.setenv('LLM_TRANSIENT_MAX_RETRIES', retries)
    monkeypatch.setenv('LLM_EVIDENCE_DIR', str(tmp_path / 'evidence'))


def test_llm_429_default_no_retry_exposes_retry_after_and_halts(monkeypatch, tmp_path):
    _setup_live_env(monkeypatch, tmp_path, retries='0')
    ledger = tmp_path / 'ledger.json'
    gate = LiveBudgetGate(ledger, max_requests=5, max_tokens=5000, output_reservation=512)

    def fake_urlopen(req, timeout=30):
        raise urllib.error.HTTPError(
            req.full_url, 429, 'Too Many Requests',
            {'Retry-After': '0.02', 'x-request-id': 'req-429-1'},
            io.BytesIO(b'{"error":"rate_limit"}'),
        )

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    llm = CompatibleLLM(budget_gate=gate)
    with pytest.raises(LLMHTTPError) as exc_info:
        llm.generate('hello')
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == pytest.approx(0.02)
    with pytest.raises(BudgetStopped):
        llm.generate('hello again')


def test_llm_429_and_open_timeout_bounded_retry_recovers(monkeypatch, tmp_path):
    _setup_live_env(monkeypatch, tmp_path, retries='1')
    ledger = tmp_path / 'ledger.json'
    gate = LiveBudgetGate(ledger, max_requests=5, max_tokens=5000, output_reservation=512)
    attempts = {'n': 0}

    def fake_urlopen_429_then_ok(req, timeout=30):
        attempts['n'] += 1
        if attempts['n'] == 1:
            raise urllib.error.HTTPError(
                req.full_url, 429, 'Too Many Requests',
                {'Retry-After': '0.01', 'x-request-id': 'req-429'},
                io.BytesIO(b'{}'),
            )
        return _FakeHTTPResponse({
            'choices': [{'message': {'content': '{"metric":"dau"}'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
        })

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen_429_then_ok)
    llm = CompatibleLLM(budget_gate=gate)
    out = llm.generate('dau')
    assert attempts['n'] == 2
    assert out['usage']['total_tokens'] == 15

    # Open timeout on attempt 1 -> recovers on attempt 2
    attempts['n'] = 0
    def fake_urlopen_open_timeout_then_ok(req, timeout=30):
        attempts['n'] += 1
        if attempts['n'] == 1:
            raise TimeoutError('connect timed out')
        return _FakeHTTPResponse({
            'choices': [{'message': {'content': '{"metric":"dau"}'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
        })

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen_open_timeout_then_ok)
    out2 = llm.generate('dau')
    assert attempts['n'] == 2
    assert out2['usage']['total_tokens'] == 15


def test_llm_read_timeout_never_retried(monkeypatch, tmp_path):
    _setup_live_env(monkeypatch, tmp_path, retries='2')
    ledger = tmp_path / 'ledger.json'
    gate = LiveBudgetGate(ledger, max_requests=5, max_tokens=5000, output_reservation=512)
    attempts = {'n': 0}

    class _ReadTimeoutResp:
        headers = {'x-request-id': 'req-read-to'}
        def read(self, _n=-1):
            raise TimeoutError('read timed out')
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=30):
        attempts['n'] += 1
        return _ReadTimeoutResp()

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    llm = CompatibleLLM(budget_gate=gate)
    with pytest.raises(RuntimeError, match='TimeoutError'):
        llm.generate('dau')
    assert attempts['n'] == 1  # Never retried after read phase begins


def test_db_timeout_classified_and_recovers(tmp_path):
    wh = Warehouse(tmp_path, storage='local')
    wh.build(profile='smoke', batch_id='b1')

    class _TimeoutWarehouse:
        storage = 'local'
        _test_skip_data_check = True
        def status(self):
            return wh.status()
        def current_batch(self):
            return wh.current_batch()
        def query(self, *args, **kwargs):
            raise TimeoutError('injected db timeout')

    planned = {
        'status': 'planned',
        'started': time.perf_counter(),
        'captured_policy_version': policy_version(),
        'captured_catalog_version': catalog_version(),
        'metric': 'gross_pay',
        'start': '2026-01-01',
        'end': wh.status()['data_as_of'],
        'dimension': None,
        'plan': {'metric': 'gross_pay', 'start': '2026-01-01', 'end': wh.status()['data_as_of'], 'dimension': None},
        'definition': '付费总额',
        'trace': [],
    }
    err_res = execute_planned_metric(planned, ADMIN, _TimeoutWarehouse(), variant='C')
    assert err_res['behavior'] == 'error'
    assert err_res['error_category'] == 'query_timeout'
    assert err_res['rows'] == []

    # Recovery on healthy warehouse
    ok_res = ask('付费总额', ADMIN, wh, mode='mock')
    assert ok_res['behavior'] == 'answer'
    assert ok_res['rows'] == [{'value': 1050.0}]


def test_spark_subprocess_timeout_raises_timeout_error(monkeypatch):
    def fake_run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=['spark-submit'], timeout=1)

    monkeypatch.setattr(subprocess, 'run', fake_run)
    with pytest.raises(TimeoutError, match='HDFS/Spark query timeout'):
        spark_run(['spark-submit'], timeout=1)


def test_vector_unavailable_b4_degradation_and_recovery(tmp_path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    store = IndexStore(tmp_path / 'kstore', repo_root, FakeEmbedding())
    store.build()

    # 1. UnavailableVectors in strict mode -> fail closed (no fabricated citations)
    svc_unavail = KnowledgeService(store, vector=UnavailableVectors(), stage2_policy=True)
    try:
        res_unavail = svc_unavail.retrieve('付费总额 口径', ADMIN, k=3)
        assert res_unavail['status'] == 'unavailable'
        assert 'dense_unavailable' in res_unavail['degraded']
        assert res_unavail['chunks'] == []
    finally:
        svc_unavail.close()

    # 2. Embedder TimeoutError in strict mode -> B4 lexical fallback when permitted, still enforces auth
    class _TimeoutEmbedder(FakeEmbedding):
        def encode(self, texts, query=False, timeout=None):
            raise TimeoutError('embedder timeout')

    store_to = IndexStore(tmp_path / 'kstore', repo_root, _TimeoutEmbedder())
    svc_to = KnowledgeService(store_to, stage2_policy=True)
    try:
        res_ok = svc_to.retrieve('付费总额 口径', ADMIN, k=3)
        assert res_ok['status'] == 'ok'
        assert 'dense_timeout' in res_ok['degraded']
        assert len(res_ok['chunks']) > 0
        # Restricted role still cannot retrieve restricted metric docs
        res_content = svc_to.retrieve('付费总额 口径', CONTENT, k=3)
        assert all(c.get('metric') != 'gross_pay' for c in res_content['chunks'])
    finally:
        svc_to.close()

    # 3. Warm-process recovery after transient UnavailableVectors (including _verify_remote=True)
    svc_rec = KnowledgeService(store, stage2_policy=True)
    try:
        svc_rec._verify_remote = True
        svc_rec.vector.verify = lambda **_kw: None
        old_vec = svc_rec.vector
        old_vec.close()
        svc_rec.vector = UnavailableVectors()
        svc_rec.config['vector_recovery_cooldown_seconds'] = 0.0
        svc_rec._last_vector_recovery = -float('inf')
        # Patch _build_vector to simulate recovered remote Qdrant with verify()
        orig_build = svc_rec._build_vector
        def _build_with_verify(start_timeout=None):
            v = orig_build(start_timeout=start_timeout)
            v.verify = lambda **_kw: None
            return v
        svc_rec._build_vector = _build_with_verify
        recovered = svc_rec.retrieve('付费总额 口径', ADMIN, k=3)
        assert recovered['status'] == 'ok'
        assert recovered['degraded'] == []
        assert len(recovered['chunks']) > 0
    finally:
        svc_rec.close()
