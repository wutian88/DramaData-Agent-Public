"""Whole-corpus sequencing; all transports and source fixtures are offline."""
import hashlib
import json
from pathlib import Path
import pytest


def test_scope_mismatch_refuses_before_activation(tmp_path,monkeypatch):
    from scripts import gemini_full as runner
    monkeypatch.setattr(runner,'load_sources',lambda *args,**kwargs:([{'doc_id':'synthetic'}],{'allowed':'hash'}))
    monkeypatch.setattr(runner,'chunk_document',lambda *args:[{'text':'approved synthetic text'}])
    auth={'scope':{'source_manifest_sha256':'wrong','ordered_unique_text_hashes_sha256':'wrong',
                   'source_documents':1,'chunks':1,'unique_texts':1}}
    with pytest.raises(RuntimeError,match='scope'):runner.scope_snapshot(tmp_path,tmp_path,auth)


def test_scope_exact_match_returns_only_unique_texts(tmp_path,monkeypatch):
    from scripts import gemini_full as runner
    from agent.knowledge.ingestion import canonical,sha
    sources={'allowed':'hash'};text='approved synthetic text'
    monkeypatch.setattr(runner,'load_sources',lambda *args,**kwargs:([{'doc_id':'synthetic'}],sources))
    monkeypatch.setattr(runner,'chunk_document',lambda *args:[{'text':text},{'text':text}])
    auth={'scope':{'source_manifest_sha256':sha(canonical(sources)),
        'ordered_unique_text_hashes_sha256':sha(canonical([sha(text.encode())])),
        'source_documents':1,'chunks':2,'unique_texts':1}}
    texts,fingerprint=runner.scope_snapshot(tmp_path,tmp_path,auth)
    assert texts==[text] and fingerprint==auth['scope']['source_manifest_sha256']


def test_changed_source_code_invalidates_offline_receipt(tmp_path):
    from scripts import gemini_full as runner
    (tmp_path/'agent'/'knowledge').mkdir(parents=True)
    p=tmp_path/'agent'/'knowledge'/'gemini.py';p.write_text('original')
    receipt=tmp_path/'receipt.json'
    receipt.write_text(json.dumps({'offline_passed':True,'code_sha256':runner.code_fingerprints(tmp_path)}))
    runner.verify_offline_receipt(tmp_path,receipt)
    p.write_text('changed')
    with pytest.raises(RuntimeError,match='offline'):runner.verify_offline_receipt(tmp_path,receipt)


def test_first_failure_stops_without_next_batch(tmp_path,monkeypatch):
    from scripts import gemini_full as runner
    monkeypatch.setattr(runner,'cached_texts',lambda *args:set(),raising=False)
    class Embedder:
        calls=0
        ledger_path=tmp_path/'ledger.json'
        lock_path=tmp_path/'ledger.lock'
        def _ledger(self):return {'requests':6+self.calls,'reserved_unknown_tokens':12288,'known_tokens':0,'halted':False}
        def encode(self,*args,**kwargs):self.calls+=1;raise RuntimeError('simulated request failed')
    e=Embedder();e.ledger_path.write_text(json.dumps(e._ledger()))
    with pytest.raises(RuntimeError):runner.fill_cache(['synthetic '+str(i) for i in range(20)],e,tmp_path/'progress.json',lambda:None)
    assert e.calls==1
    assert json.loads((tmp_path/'progress.json').read_bytes())['status']=='stopped'


def test_daily_quota_pause_is_zero_send(tmp_path,monkeypatch):
    from scripts import gemini_full as runner
    monkeypatch.setattr(runner,'cached_texts',lambda *args:set(),raising=False)
    from agent.knowledge.gemini import Deferred
    class Embedder:
        calls=0
        def _ledger(self):return {'requests':6,'reserved_unknown_tokens':12288,'known_tokens':0}
        def encode(self,*args,**kwargs):raise Deferred('daily quota deferred',10000)
    result=runner.fill_cache(['synthetic'],Embedder(),tmp_path/'progress.json',lambda:None)
    assert result['status']=='paused_daily_quota' and result['requests']==6


def test_resumption_starts_at_cached_count_without_reencoding_prefix(tmp_path,monkeypatch):
    from scripts import gemini_full as runner
    texts=['synthetic '+str(i) for i in range(20)]
    monkeypatch.setattr(runner,'cached_texts',lambda *args:set(texts[:10]),raising=False)
    monkeypatch.setattr(runner,'cache_contains',lambda *args:True)
    class Embedder:
        calls=[]
        def _ledger(self):return {'requests':105+len(self.calls),'reserved_unknown_tokens':2060288,'known_tokens':0}
        def encode(self,batch,**kwargs):self.calls.append(batch);return [[1.0]+[0.0]*767 for _ in batch]
    e=Embedder()
    result=runner.fill_cache(texts,e,tmp_path/'progress.json',lambda:None)
    assert e.calls==[texts[10:]]
    assert result['completed_unique_texts']==20 and result['status']=='corpus_cached'


def test_cached_document_inventory_excludes_query_cache(tmp_path):
    from scripts import gemini_full as runner
    from agent.knowledge.gemini import digest,GeminiEmbedding
    from types import SimpleNamespace
    import sqlite3
    path=tmp_path/'cache.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE vectors(key TEXT PRIMARY KEY,vector TEXT NOT NULL)')
        v=json.dumps([1.0]+[0.0]*767)
        db.execute('INSERT INTO vectors VALUES (?,?)',(digest(['v','RETRIEVAL_DOCUMENT','document']),v))
        db.execute('INSERT INTO vectors VALUES (?,?)',(digest(['v','RETRIEVAL_QUERY','query']),v))
    e=SimpleNamespace(cache_path=path,version='v',_vector=GeminiEmbedding._vector)
    assert runner.cached_texts(e,['document','query'])=={'document'}


def test_live_text_policy_uses_only_registered_synthetic_sources(tmp_path,monkeypatch):
    from scripts import gemini_full as runner
    from agent.knowledge.ingestion import sha
    docs=[{'path':'metrics/m1.yaml','text':'catalog fact'},
          {'path':'docs/knowledge/approved_rules.json','text':'approved rule'},
          {'path':'corpus/generated.json','text':'synthetic chunk'}]
    monkeypatch.setattr(runner,'load_sources',lambda *args,**kwargs:(docs,{}))
    monkeypatch.setattr(runner,'chunk_document',lambda doc,*args:[{'text':doc['text']}])
    assert runner.synthetic_text_hashes(tmp_path,tmp_path)==[sha(b'synthetic chunk')]


def test_provider_daily_429_persists_progress_and_absolute_halt(tmp_path):
    from agent.knowledge import gemini as m
    from scripts import gemini_full as runner
    from test_knowledge_gemini_backend import datetime_timestamp, response, setup_backend

    now = datetime_timestamp('2026-11-19T12:00:00+00:00')
    retry_at = datetime_timestamp('2026-11-20T09:00:00+00:00')
    calls = []

    def transport(*args):
        calls.append(args)
        if len(calls) == 1:
            return response(*args)
        raise m.GeminiHTTPError({'http_status': 429, 'provider_status': 'RESOURCE_EXHAUSTED',
                                'provider_message': 'Requests per day exceeded', 'retry_after': retry_at})

    backend, texts, _ = setup_backend(tmp_path, transport, clock=lambda: now)
    backend.retry_transient = True
    backend.encode(texts[:1])
    progress = tmp_path / 'progress.json'
    assert runner.fill_cache(texts[:3], backend, progress, lambda: None) == json.loads(progress.read_bytes())
    result = json.loads(progress.read_bytes())
    assert result['status'] == 'paused_daily_quota' and result['completed_unique_texts'] == 1
    assert result['retry_after'] == retry_at and result['requests'] == 8
    state = backend._ledger()
    assert state['halted'] is True and state['retry_after'] == retry_at
    assert state['events'][-1]['failure_kind'] == 'daily_quota' and len(calls) == 2


def test_runner_refuses_early_resume_before_release_or_progress_write(tmp_path, monkeypatch):
    import sys
    from agent.knowledge import gemini as m
    from scripts import gemini_full as runner

    target = tmp_path / 'api' / 'gemini'
    target.mkdir(parents=True)
    path = target / 'gemini_embedding_usage.json'
    progress = target / 'full_progress.json'
    m.atomic_json(path, {'halted': True, 'retry_after': 130, 'full_authorization': {'sha256': 'fixture'}})
    m.atomic_json(progress, {'status': 'paused_daily_quota', 'completed_unique_texts': 1})
    before = path.read_bytes(), progress.read_bytes()
    monkeypatch.setattr(sys, 'argv', ['gemini_full.py', 'start', '--store', str(tmp_path)])
    monkeypatch.setattr(runner.time, 'time', lambda: 100)
    monkeypatch.setattr(runner, 'require_release', lambda root: pytest.fail('release checked before halt'))
    with pytest.raises(RuntimeError, match='30 seconds remaining'):
        runner.main()
    assert (path.read_bytes(), progress.read_bytes()) == before


@pytest.mark.parametrize('batch_size', [10, 100])
@pytest.mark.parametrize('rollback', ['activation', 'event'])
def test_clock_rollback_pauses_without_sleep_send_or_ledger_change(tmp_path, monkeypatch, batch_size, rollback):
    from agent.knowledge import gemini
    from scripts import gemini_full as runner
    from test_knowledge_gemini_backend import response, setup_backend

    now = [1800000000.]
    calls = []

    def transport(*args):
        calls.append(args)
        return response(*args)

    backend, texts, _ = setup_backend(tmp_path, transport, clock=lambda: now[0])
    backend.batch_size = batch_size
    if rollback == 'event':
        backend.encode(texts[:1])
    before = backend.ledger_path.read_bytes()
    before_calls = len(calls)
    now[0] -= 120 if rollback == 'activation' else 1
    monkeypatch.setattr(runner.time, 'sleep', lambda _: pytest.fail('clock rollback must not sleep'))
    monkeypatch.setattr(gemini.GeminiEmbedding, '_post', lambda *a: pytest.fail('no real HTTP'))
    progress = tmp_path / 'progress.json'

    result = runner.fill_cache(texts[:3], backend, progress, lambda: None, batch_size=batch_size)

    assert result == json.loads(progress.read_bytes())
    assert result['status'] == 'paused_clock_skew'
    assert result['reason'] == 'clock moved backwards' and result['retry_after_seconds'] == 60.
    assert result['completed_unique_texts'] == (1 if rollback == 'event' else 0)
    assert len(calls) == before_calls
    assert backend.ledger_path.read_bytes() == before


def test_minute_deferred_still_waits_and_reuses_the_same_batch(tmp_path, monkeypatch):
    from agent.knowledge.gemini import Deferred
    from scripts import gemini_full as runner

    clock = [0.]
    sleeps = []
    batches = []
    monkeypatch.setattr(runner.time, 'monotonic', lambda: clock[0])

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(runner.time, 'sleep', sleep)
    monkeypatch.setattr(runner, 'cached_texts', lambda *a: set())
    monkeypatch.setattr(runner, 'cache_contains', lambda *a: True)

    class Embedder:
        def _ledger(self):
            return dict(requests=0, known_tokens=0, reserved_unknown_tokens=0, halted=False)

        def encode(self, batch, **kwargs):
            batches.append(batch)
            if len(batches) == 1:
                raise Deferred('minute quota deferred', 6.)

    result = runner.fill_cache(['synthetic'], Embedder(), tmp_path / 'progress.json', lambda: None)
    assert result['status'] == 'corpus_cached' and batches == [['synthetic'], ['synthetic']]
    assert len(sleeps) == 2 and max(sleeps) <= 5 and sum(sleeps) == pytest.approx(6.05)
