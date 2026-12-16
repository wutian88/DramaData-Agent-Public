import json
import pytest


def test_paid_embedding_batches_validates_vectors_caches_and_records_only_hashes(tmp_path):
    from agent.knowledge.remote import DashScopeEmbedding
    bodies=[]
    def transport(body,headers,timeout):
        bodies.append(body)
        assert headers['Authorization']=='Bearer secret-not-in-ledger'
        return dict(id='test-request',model='qwen3.7-text-embedding-flash',usage={'prompt_tokens':5,'total_tokens':5},
                    data=[{'index':i,'embedding':[1.0]+[0.0]*255} for i,_ in enumerate(body['input'])])
    e=DashScopeEmbedding(tmp_path,api_key='secret-not-in-ledger',transport=transport)
    texts=['synthetic text '+str(i) for i in range(11)]
    a=e.encode(texts)
    assert len(a)==11 and len(bodies)==2 and max(len(x['input']) for x in bodies)<=10
    assert e.encode(texts)==a and len(bodies)==2
    raw=e.ledger_path.read_text()
    assert 'secret-not-in-ledger' not in raw and 'synthetic text' not in raw
    assert json.loads(raw)['requests']==2 and json.loads(raw)['known_tokens']==10


def test_budget_exhaustion_does_not_send_and_failure_does_not_retry(tmp_path):
    from agent.knowledge.remote import DashScopeEmbedding
    sent=[]
    def failure(*args):sent.append(True);raise TimeoutError('sensitive transport message')
    e=DashScopeEmbedding(tmp_path,api_key='secret',transport=failure,max_requests=1)
    with pytest.raises(RuntimeError):e.encode(['synthetic'])
    with pytest.raises(RuntimeError):e.encode(['synthetic'])
    assert len(sent)==1
    ledger=json.loads(e.ledger_path.read_text())
    assert ledger['requests']==1 and ledger['reserved_unknown_tokens']>0
    assert 'sensitive transport message' not in e.ledger_path.read_text()


def test_invalid_response_stays_unknown_and_is_never_cached(tmp_path):
    from agent.knowledge.remote import DashScopeEmbedding
    e=DashScopeEmbedding(tmp_path,api_key='secret',transport=lambda *a:dict(usage={'total_tokens':1},data=[]))
    with pytest.raises(RuntimeError):e.encode(['synthetic'])
    assert json.loads(e.ledger_path.read_text())['reserved_unknown_tokens']>0


def test_disabled_real_network_never_reserves_or_counts_a_call(tmp_path, monkeypatch):
    from agent.knowledge.remote import DashScopeEmbedding
    monkeypatch.delenv('KNOWLEDGE_ALLOW_PAID', raising=False)
    e=DashScopeEmbedding(tmp_path,api_key='secret')
    before=e.ledger_path.read_bytes()
    with pytest.raises(RuntimeError,match='disabled'):
        e.encode(['synthetic uncached text'])
    assert e.ledger_path.read_bytes()==before


def test_cache_lock_obeys_whole_query_deadline_without_network(tmp_path):
    import sqlite3,time
    from agent.knowledge.remote import DashScopeEmbedding
    e=DashScopeEmbedding(tmp_path,api_key='secret',transport=lambda *a:pytest.fail('no network'))
    lock=sqlite3.connect(e.cache_path)
    lock.execute('BEGIN EXCLUSIVE')
    try:
        started=time.monotonic()
        with pytest.raises((sqlite3.OperationalError,TimeoutError)):
            e.encode(['synthetic'],timeout=.05)
        assert time.monotonic()-started<.4
        assert json.loads(e.ledger_path.read_text())['requests']==0
    finally:
        lock.rollback();lock.close()


def test_post_response_cache_write_uses_remaining_deadline_and_keeps_usage(tmp_path,monkeypatch):
    import sqlite3,time
    from types import SimpleNamespace
    import agent.knowledge.remote as module
    from agent.knowledge.remote import DashScopeEmbedding
    locks=[]
    clock=[100.0]
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:clock[0],time=time.time))
    def transport(body,headers,timeout):
        clock[0]+=.08
        lock=sqlite3.connect(tmp_path/'embedding_cache.sqlite')
        lock.execute('BEGIN EXCLUSIVE');locks.append(lock)
        return dict(id='synthetic',model='qwen3.7-text-embedding-flash',usage={'total_tokens':5},
                    data=[{'index':0,'embedding':[1.0]+[0.0]*255}])
    cache_pragmas=[]
    class MeasuredEmbedding(DashScopeEmbedding):
        @staticmethod
        def _cache_batch(db,batch,vectors,deadline):
            db.set_trace_callback(lambda sql:cache_pragmas.append(sql) if sql.startswith('PRAGMA busy_timeout=') else None)
            return DashScopeEmbedding._cache_batch(db,batch,vectors,deadline)
    e=MeasuredEmbedding(tmp_path,api_key='secret',transport=transport)
    try:
        result=e.encode(['synthetic'],timeout=.1)
        # Assert the budget actually given to SQLite, independent of OS scheduling/fsync.
        # The transport has consumed 80 ms from the original 100 ms deadline.
        assert cache_pragmas and all(1<=int(sql.split('=')[1])<=20 for sql in cache_pragmas)
        assert len(result)==1
        ledger=json.loads(e.ledger_path.read_text())
        assert ledger['requests']==1 and ledger['known_tokens']==5
    finally:
        for lock in locks:lock.rollback();lock.close()
