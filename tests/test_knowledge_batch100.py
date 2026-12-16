"""Batch100 regressions: fake transports only; no keys or network."""
import json
import pytest
from test_knowledge_gemini_backend import setup_backend,response
from agent.knowledge import gemini
from scripts import gemini_full as runner


def test_hundred_items_one_http_preserves_version_and_reservations(tmp_path):
    calls=[]
    def transport(body,headers,timeout):
        state=json.loads((tmp_path/'gemini_embedding_usage.json').read_bytes())
        assert state['events'][-1]['status']=='reserved'
        assert state['events'][-1]['reserved_tokens']==204800
        calls.append(body);return response(body,headers,timeout)
    e,texts,_=setup_backend(tmp_path,transport,clock=lambda:1800000000.)
    version=e.version;e.batch_size=100
    assert len(e.encode(texts[:100]))==100
    assert len(calls)==1 and len(calls[0]['requests'])==100
    state=e._ledger();assert state['requests']==7 and state['quota_units']==106
    assert state['reserved_unknown_tokens']==217088 and e.version==version
    e.encode(texts[:100]);assert len(calls)==1
    with pytest.raises(gemini.Deferred):e.encode(texts[100:200])
    assert len(calls)==1 and not e._ledger()['halted']


def test_second_batch_after_60_seconds(tmp_path):
    now=[1800000000.];calls=[]
    def transport(*args):calls.append(args[0]);return response(*args)
    e,texts,_=setup_backend(tmp_path,transport,clock=lambda:now[0]);e.batch_size=100
    e.encode(texts[:100]);now[0]+=60.05;e.encode(texts[100:200])
    assert [len(b['requests']) for b in calls]==[100,100]


def test_429_retains_full_reservation_and_never_retries(tmp_path):
    calls=[]
    def transport(*args):
        calls.append(1);raise gemini.GeminiHTTPError({'http_status':429})
    e,texts,_=setup_backend(tmp_path,transport,clock=lambda:1800000000.);e.batch_size=100
    with pytest.raises(RuntimeError,match='failed'):e.encode(texts[:100])
    state=e._ledger();assert state['halted'] and state['events'][-1]['count']==100
    assert state['reserved_unknown_tokens']==217088
    with pytest.raises(RuntimeError,match='halted'):e.encode(texts[100:200])
    assert len(calls)==1


def test_hard_total_budget_zero_send(tmp_path):
    calls=[]
    e,texts,_=setup_backend(tmp_path,lambda *a:calls.append(a));e.batch_size=100
    state=e._ledger();state['quota_units']=6100;gemini.atomic_json(e.ledger_path,state)
    with pytest.raises(RuntimeError,match='budget'):e.encode(texts[:100])
    assert calls==[] and e._ledger()['requests']==6


def test_runner_100_then_partial_budget_tail_without_restart(tmp_path,monkeypatch):
    calls=[];texts=[f'synthetic{i}' for i in range(260)]
    monkeypatch.setattr(runner,'cached_texts',lambda *a:set(texts[:10]))
    monkeypatch.setattr(runner,'cache_contains',lambda *a:True)
    class E:
        state=dict(requests=7,quota_units=5995,known_tokens=0,reserved_unknown_tokens=5995*2048,
                   limits=dict(max_requests=620,max_input_items=6145,max_input_tokens=12584960))
        def _ledger(self):return self.state
        def encode(self,batch,**kw):
            calls.append(batch);self.state['requests']+=1;self.state['quota_units']+=len(batch)
            self.state['reserved_unknown_tokens']+=len(batch)*2048
    result=runner.fill_cache(texts,E(),tmp_path/'progress.json',lambda:None,batch_size=100)
    assert [len(x) for x in calls]==[100,50]
    assert calls[0]==texts[10:110] and calls[1]==texts[110:160]
    assert result['completed_unique_texts']==160 and result['status']=='paused_total_budget_exhausted'
