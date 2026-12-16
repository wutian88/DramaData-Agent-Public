"""Finite Gemini grant, fake HTTP and cross-process regression. No actual requests."""
from pathlib import Path
import hashlib,json,sqlite3,sys,time
import pytest
sys.path.insert(0,str(Path(__file__).parent))
DEMO_QUERY='合成示例中，播放量是什么意思？'


def setup_backend(tmp_path,transport=None,clock=None):
    """Portable original-schema history; never copies a real ledger/cache."""
    from agent.knowledge import gemini as g
    texts=[f'fixture document {i}' for i in range(6139)]
    hashes=[hashlib.sha256(t.encode()).hexdigest() for t in texts]
    events=[dict(request_number=i+1,count=1,reserved_tokens=2048,
                 status='failed_unknown_usage' if i<3 else 'success_unknown_usage',
                 task='RETRIEVAL_DOCUMENT',input_hashes=[g.digest(['historical',i])]) for i in range(6)]
    ledger=dict(config_sha256='923a985b427567acda860a069360caa8471b5371cb5e41ff16e5b64f421d1f7e',
        requests=6,quota_units=6,known_tokens=0,reserved_unknown_tokens=12288,
        limits={'max_requests':6,'max_input_tokens':12288},events=events)
    path=tmp_path/'gemini_embedding_usage.json';g.atomic_json(path,ledger)
    grant=dict(approved=True,task='RETRIEVAL_DOCUMENT',automatic_retry=False,stop_on_failure=True,
        additional_limits={'http_requests':614,'input_items':6139,'reserved_input_tokens':12572672},
        cumulative_limits={'http_requests':620,'reserved_input_tokens':12584960},
        batch_size=10,dimensions=768,endpoint=g.ENDPOINT,model='gemini-embedding-001',
        baseline={'ledger_sha256':hashlib.sha256(path.read_bytes()).hexdigest()},
        scope={'ordered_unique_text_hashes_sha256':g.digest(hashes),'source_manifest_sha256':'a'*64})
    g.activate_full_corpus(tmp_path,grant,text_hashes=hashes,source_fingerprint='a'*64,
        release=True,integration_verified=True,offline_verified=True,now=(clock()-61 if clock else time.time()-61))
    backend=g.GeminiEmbedding(tmp_path,transport=transport or response,clock=clock or time.time)
    with sqlite3.connect(backend.cache_path) as db:
        for task,text in [('RETRIEVAL_QUERY',DEMO_QUERY),('RETRIEVAL_DOCUMENT','demo document one'),('RETRIEVAL_DOCUMENT','demo document two')]:
            key=g.digest([backend.version,task,text])
            db.execute('INSERT INTO vectors VALUES (?,?)',(key,json.dumps([1.0]+[0.0]*767)))
    return backend,texts,grant

def response(body,headers,timeout):
    return {'embeddings':[{'values':[1.0]+[0.0]*767} for _ in body['requests']]}

def test_migration_cache_and_resume(tmp_path):
    g,texts,grant=setup_backend(tmp_path)
    state=g._ledger();assert state['requests']==6 and state['reserved_unknown_tokens']==12288
    assert state['limits']=={'max_requests':620,'max_input_tokens':12584960,'max_input_items':6145}
    assert len(g.encode([DEMO_QUERY],query=True))==1
    before=g.ledger_path.read_bytes()
    from agent.knowledge import gemini
    gemini.activate_full_corpus(tmp_path,grant,text_hashes=[hashlib.sha256(t.encode()).hexdigest() for t in texts],source_fingerprint=grant['scope']['source_manifest_sha256'],release=True,integration_verified=True,offline_verified=True)
    assert g.ledger_path.read_bytes()==before

def test_unknown_query_scope_and_gates(tmp_path,monkeypatch):
    calls=[]
    g,texts,_=setup_backend(tmp_path,lambda *args:calls.append(args))
    with pytest.raises(RuntimeError,match='scope'):g.encode(['unknown'],query=True)
    assert calls==[]
    g.real_network=True
    monkeypatch.setenv('KNOWLEDGE_ALLOW_PAID','0');monkeypatch.setenv('KNOWLEDGE_ALLOW_GEMINI','0')
    with pytest.raises(RuntimeError,match='disabled'):g.encode(texts[:1])
    assert g._ledger()['requests']==6

def test_durable_reservation_dedup_and_missing_usage(tmp_path):
    calls=[]
    def transport(body,headers,timeout):
        s=json.loads((tmp_path/'gemini_embedding_usage.json').read_bytes())
        assert s['requests']==7 and s['events'][-1]['status']=='reserved'
        calls.append(body);return response(body,headers,timeout)
    g,texts,_=setup_backend(tmp_path,transport)
    assert len(g.encode([texts[0],texts[0]]))==2
    assert len(calls)==1 and g._ledger()['quota_units']==7
    assert g._ledger()['reserved_unknown_tokens']==14336
    g.encode(texts[:1]);assert len(calls)==1

@pytest.mark.parametrize('bad',[{'embeddings':[]}, {'embeddings':[{'values':[1]+[0]*767}],'usageMetadata':{'promptTokenCount':True}}])
def test_failure_persistent_halt(tmp_path,bad):
    g,texts,_=setup_backend(tmp_path,lambda *args:bad)
    with pytest.raises(RuntimeError,match='failed'):g.encode(texts[:1])
    assert g._ledger()['halted'] is True
    with pytest.raises(RuntimeError,match='halt'):g.encode(texts[1:2])
    assert g._ledger()['requests']==7

def test_usage_reconciliation(tmp_path):
    def transport(*args):
        r=response(*args);r['usageMetadata']={'promptTokenCount':7};return r
    g,texts,_=setup_backend(tmp_path,transport)
    g.encode(texts[:1]);s=g._ledger()
    assert s['known_tokens']==7 and s['reserved_unknown_tokens']==12288

def test_whole_call_preflight_zero_send(tmp_path):
    g,texts,_=setup_backend(tmp_path)
    s=g._ledger();s['requests']=619
    from agent.knowledge import gemini;gemini.atomic_json(g.ledger_path,s)
    with pytest.raises(RuntimeError,match='budget'):g.encode(texts[:11])
    assert g._ledger()['requests']==619

def test_minute_defers_without_halt(tmp_path):
    from agent.knowledge import gemini
    g,texts,_=setup_backend(tmp_path,clock=lambda:1800000000.)
    g.encode(texts[:10])
    with pytest.raises(gemini.Deferred) as exc:g.encode(texts[10:20])
    assert exc.value.retry_after>0 and not g._ledger()['halted']
    assert g._ledger()['requests']==7

def test_daily_defers_without_reserve(tmp_path):
    from agent.knowledge import gemini
    g,texts,_=setup_backend(tmp_path,clock=lambda:1800000000.)
    s=g._ledger();s['daily_items'][gemini.pacific_day(1800000000.)]=1000
    gemini.atomic_json(g.ledger_path,s)
    with pytest.raises(gemini.Deferred):g.encode(texts[:1])
    assert g._ledger()['requests']==6


def process_encode(base,text,queue):
    from agent.knowledge import gemini
    try:
        g=gemini.GeminiEmbedding(base,transport=response)
        g.encode([text],timeout=5);queue.put('ok')
    except Exception as e:queue.put(type(e).__name__)

def process_hold(lock,ready):
    import portalocker,time
    with portalocker.Lock(lock,timeout=1):
        ready.set();time.sleep(1)

def test_two_process_cache_contention(tmp_path):
    import multiprocessing
    g,texts,_=setup_backend(tmp_path)
    ctx=multiprocessing.get_context('spawn');q=ctx.Queue()
    ps=[ctx.Process(target=process_encode,args=(str(tmp_path),texts[0],q)) for _ in range(2)]
    for p in ps:p.start()
    for p in ps:p.join(15);assert p.exitcode==0
    assert sorted(q.get(timeout=2) for _ in ps)==['ok','ok']
    assert g._ledger()['requests']==7

def test_lock_timeout_zero_send(tmp_path):
    import multiprocessing
    g,texts,_=setup_backend(tmp_path)
    ctx=multiprocessing.get_context('spawn');ready=ctx.Event()
    p=ctx.Process(target=process_hold,args=(str(g.lock_path),ready));p.start()
    assert ready.wait(5)
    try:
        with pytest.raises(TimeoutError):g.encode(texts[:1],timeout=.05)
    finally:p.join(5)
    assert g._ledger()['requests']==6

def test_source_fingerprint_checked_before_reservation(tmp_path):
    g,texts,_=setup_backend(tmp_path)
    g.scope_validator=lambda:'changed'
    with pytest.raises(RuntimeError,match='fingerprint'):g.encode(texts[:1])
    assert g._ledger()['requests']==6


def test_explicit_daily_override_preserves_minute_limit(tmp_path):
    from agent.knowledge import gemini
    g,texts,_=setup_backend(tmp_path,clock=lambda:1800000000.)
    state=g._ledger();state['daily_items'][gemini.pacific_day(1800000000.)]=1000
    state['daily_quota_override']={'approved':True,'mode':'provider_until_error',
        'full_grant_sha256':state['full_authorization']['sha256']}
    gemini.atomic_json(g.ledger_path,state)
    g.encode(texts[:10])
    assert g._ledger()['requests']==7
    with pytest.raises(gemini.Deferred):g.encode(texts[10:20])
    assert g._ledger()['requests']==7


def test_wrong_grant_daily_override_still_defers(tmp_path):
    from agent.knowledge import gemini
    g,texts,_=setup_backend(tmp_path,clock=lambda:1800000000.)
    state=g._ledger();state['daily_items'][gemini.pacific_day(1800000000.)]=1000
    state['daily_quota_override']={'approved':True,'mode':'provider_until_error','full_grant_sha256':'wrong'}
    gemini.atomic_json(g.ledger_path,state)
    with pytest.raises(gemini.Deferred):g.encode(texts[:1])
    assert g._ledger()['requests']==6


def test_daily_override_server429_still_stops_persistently(tmp_path):
    from agent.knowledge import gemini
    def exhausted(*args):raise gemini.GeminiHTTPError({'http_status':429,'provider_status':'RESOURCE_EXHAUSTED'})
    g,texts,_=setup_backend(tmp_path,transport=exhausted,clock=lambda:1800000000.)
    state=g._ledger();state['daily_items'][gemini.pacific_day(1800000000.)]=1000
    state['daily_quota_override']={'approved':True,'mode':'provider_until_error',
        'full_grant_sha256':state['full_authorization']['sha256']}
    gemini.atomic_json(g.ledger_path,state)
    with pytest.raises(RuntimeError,match='failed'):g.encode(texts[:10])
    state=g._ledger()
    assert state['requests']==7 and state['halted']
    assert state['events'][-1]['diagnostic']['http_status']==429
    with pytest.raises(RuntimeError,match='halt'):g.encode(texts[10:20])

@pytest.fixture(autouse=True)
def no_paid_network(monkeypatch):
    import socket
    from agent.knowledge import gemini
    monkeypatch.setenv('KNOWLEDGE_ALLOW_PAID','0')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_GEMINI','0')
    def forbidden(*args,**kwargs):raise AssertionError('network/key access forbidden in backend tests')
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    monkeypatch.setattr(gemini.GeminiEmbedding,'_read_key',forbidden)


@pytest.mark.parametrize('header, retry_info, expected', [
    ('7', '4.5s', 7),
    ('Thu, 19 Nov 2026 12:00:07 GMT', '9.5s', 9.5),
    ('invalid', '3.25s', 3.25),
])
def test_provider_429_retry_after_is_absolute(header, retry_info, expected):
    from agent.knowledge import gemini as m
    now = datetime_timestamp('2026-11-19T12:00:00+00:00')
    raw = m.canonical({'error': {'details': [{
        '@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': retry_info,
    }]}})
    diagnostic = m.safe_http_error(429, raw, (), header, now=now)
    assert diagnostic['retry_after'] == now + expected


@pytest.mark.parametrize('kind', ['minute429', 'timeout', 'connection', 'http503'])
def test_capped_transient_retries_account_for_each_attempt(tmp_path, monkeypatch, kind):
    import httpx
    from agent.knowledge import gemini as m
    now = datetime_timestamp('2026-11-19T12:00:00+00:00')
    waits = []
    calls = []

    def sleep(delay):
        nonlocal now
        waits.append(delay)
        now += delay

    def transport(body, headers, timeout):
        calls.append(body)
        if kind == 'minute429':
            raise m.GeminiHTTPError({'http_status': 429, 'provider_status': 'RESOURCE_EXHAUSTED',
                                    'provider_message': 'Requests per minute', 'retry_after': now + .25})
        if kind == 'timeout':
            raise httpx.ReadTimeout('injected timeout')
        if kind == 'connection':
            raise httpx.ConnectError('injected connection error')
        raise m.GeminiHTTPError({'http_status': 503})

    backend, texts, _ = setup_backend(tmp_path, transport, clock=lambda: now)
    backend.retry_transient = True
    monkeypatch.setattr(m.time, 'sleep', sleep)
    with pytest.raises(RuntimeError, match='halted'):
        backend.encode(texts[:1])
    state = backend._ledger()
    assert waits == [1, 2]
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert state['halted'] is True and state['requests'] == 9 and state['quota_units'] == 9
    assert state['reserved_unknown_tokens'] == 9 * 2048
    assert [event['status'] for event in state['events'][-3:]] == ['failed_unknown_usage'] * 3
    if kind == 'minute429':
        assert state['retry_after'] == now + .25
        with pytest.raises(RuntimeError, match='1 seconds remaining'):
            backend.encode(texts[1:2])
    else:
        assert 'retry_after' not in state


def test_transient_retry_success_preserves_previous_attempt_and_cache(tmp_path, monkeypatch):
    from agent.knowledge import gemini as m
    calls = []

    def transport(*args):
        calls.append(args)
        if len(calls) == 1:
            raise ConnectionError('injected failure')
        return response(*args)

    backend, texts, _ = setup_backend(tmp_path, transport)
    backend.retry_transient = True
    monkeypatch.setattr(m.time, 'sleep', lambda delay: None)
    assert backend.encode(texts[:1]) == [[1.0] + [0.0] * 767]
    state = backend._ledger()
    assert state['halted'] is False and 'retry_after' not in state
    assert [event['status'] for event in state['events'][-2:]] == [
        'failed_unknown_usage', 'success_unknown_usage',
    ]
    backend.encode(texts[:1])
    assert len(calls) == 2


def test_location_400_stops_without_quota_error_or_retry(tmp_path):
    from agent.knowledge import gemini as m
    calls = []

    def transport(*args):
        calls.append(args)
        raise m.GeminiHTTPError({'http_status': 400, 'provider_status': 'FAILED_PRECONDITION',
                                'provider_message': 'User location is not supported for the API use.'})

    backend, texts, _ = setup_backend(tmp_path, transport)
    backend.retry_transient = True
    with pytest.raises(RuntimeError, match='check network egress'):
        backend.encode(texts[:1])
    state = backend._ledger()
    assert state['halted'] is True and state['requests'] == 7
    assert state['events'][-1]['failure_kind'] == 'unsupported_location'
    assert 'retry_after' not in state and len(calls) == 1


def test_approved_resumption_also_checks_persisted_retry_after(tmp_path):
    from agent.knowledge import gemini as m
    backend, _, path, approval = halted_fixture(tmp_path)
    state = backend._ledger()
    now = datetime_timestamp('2026-11-18T08:00:00+00:00')
    state['retry_after'] = now + 17
    m.atomic_json(backend.ledger_path, state)
    before = backend.ledger_path.read_bytes()
    with pytest.raises(RuntimeError, match='17 seconds remaining'):
        m.resume_after_reset(tmp_path, path, expected_approval_sha256=m.digest(approval), now=now)
    assert backend.ledger_path.read_bytes() == before


def halted_fixture(tmp_path):
    from agent.knowledge import gemini as m
    failed_at=datetime_timestamp('2026-11-17T22:00:00+00:00')
    backend,texts,grant=setup_backend(tmp_path,clock=lambda:failed_at+1)
    state=backend._ledger()
    for number in range(7,107):
        state['events'].append(dict(request_number=number,count=10,reserved_tokens=20480,
            timestamp=failed_at-(106-number)*61,task='RETRIEVAL_DOCUMENT',input_hashes=[],
            status='failed_unknown_usage' if number==106 else 'success_unknown_usage',
            **({'diagnostic':{'http_status':429,'provider_status':'RESOURCE_EXHAUSTED'}} if number==106 else {})))
    state.update(requests=106,quota_units=1006,reserved_unknown_tokens=2060288,halted=True,
                 control_reason='provider_429')
    m.atomic_json(backend.ledger_path,state)
    approval=dict(approved=True,action='resume_after_pacific_reset',user_reply='今天16点自动继续，沿用原总预算',
        full_grant_sha256=state['full_authorization']['sha256'],expected_failed_request=106,
        expected_failed_event_sha256=m.digest(state['events'][-1]),
        not_before='2026-11-18T08:00:00+00:00',cumulative_limits=m.LIMITS)
    path=tmp_path/'resume_approval.json';m.atomic_json(path,approval)
    return backend,texts,path,approval


def datetime_timestamp(value):
    from datetime import datetime
    return datetime.fromisoformat(value).timestamp()


def test_resume_after_reset_preserves_all_usage_and_old_failure(tmp_path):
    from agent.knowledge import gemini as m
    backend,texts,path,approval=halted_fixture(tmp_path)
    before=backend._ledger()
    result=m.resume_after_reset(tmp_path,path,expected_approval_sha256=m.digest(approval),
        now=datetime_timestamp('2026-11-18T08:00:00+00:00'))
    after=backend._ledger()
    assert result==after['resume_events'][-1]
    for key in ('requests','quota_units','known_tokens','reserved_unknown_tokens','events','config_sha256','limits','full_authorization','daily_items'):
        assert after[key]==before[key]
    assert not after['halted'] and 'control_reason' not in after
    assert after['events'][-1]['status']=='failed_unknown_usage'
    with pytest.raises(RuntimeError):m.resume_after_reset(tmp_path,path,expected_approval_sha256=m.digest(approval),now=datetime_timestamp('2026-11-18T08:01:00+00:00'))

@pytest.mark.parametrize('mutation',['before_reset','wrong_grant','wrong_approval','new_failure','reserved','non429'])
def test_resume_rejects_without_writing(tmp_path,mutation):
    from agent.knowledge import gemini as m
    backend,texts,path,approval=halted_fixture(tmp_path)
    now=datetime_timestamp('2026-11-18T08:00:00+00:00');sha=m.digest(approval)
    state=backend._ledger()
    if mutation=='before_reset':now-=1
    if mutation=='wrong_grant':approval['full_grant_sha256']='wrong';m.atomic_json(path,approval);sha=m.digest(approval)
    if mutation=='wrong_approval':sha='wrong'
    if mutation=='new_failure':state['requests']=107;state['events'][-1]['request_number']=107
    if mutation=='reserved':state['events'][-2]['status']='reserved'
    if mutation=='non429':state['events'][-1]['diagnostic']['http_status']=500
    m.atomic_json(backend.ledger_path,state);before=backend.ledger_path.read_bytes()
    with pytest.raises(RuntimeError):m.resume_after_reset(tmp_path,path,expected_approval_sha256=sha,now=now)
    assert backend.ledger_path.read_bytes()==before


def test_narrow_scope_blocks_authority_misses_but_reads_existing_cache(tmp_path):
    from agent.knowledge import gemini as m
    backend,texts,_=setup_backend(tmp_path)
    s=backend._ledger();hashes=[hashlib.sha256(texts[0].encode()).hexdigest()]
    scope=dict(approved=True,policy='synthetic_only',user_reply='只发送合成语料',full_grant_sha256=s['full_authorization']['sha256'],
        text_hashes=hashes,source_fingerprint='b'*64)
    m.activate_live_scope(tmp_path,scope,expected_scope_sha256=m.digest(scope))
    backend.scope_validator=lambda:'b'*64
    backend.encode(texts[:1])
    with pytest.raises(RuntimeError,match='scope'):backend.encode(texts[1:2])
    assert len(backend.encode(['demo document one']))==1
    assert len(backend.encode([DEMO_QUERY],query=True))==1
    with pytest.raises(RuntimeError,match='scope'):backend.encode(['unknown query'],query=True)
    assert backend._ledger()['requests']==7

def invalid_response(case):
    vector=[1.0]+[0.0]*767
    if case=='dimension':return {'embeddings':[{'values':vector[:-1]}]}
    if case=='count':return {'embeddings':[]}
    if case=='nan':vector[1]=float('nan')
    if case=='inf':vector[1]=float('inf')
    if case=='zero':vector=[0.0]*768
    if case=='size':return {'embeddings':[{'values':vector}],'padding':'x'*1048576}
    if case=='usage_negative':return {'embeddings':[{'values':vector}],'usageMetadata':{'promptTokenCount':-1}}
    if case=='usage_over':return {'embeddings':[{'values':vector}],'usageMetadata':{'promptTokenCount':2049}}
    if case=='usage_string':return {'embeddings':[{'values':vector}],'usageMetadata':{'promptTokenCount':'1'}}
    if case=='index':return {'embeddings':[{'values':vector,'index':1}]}
    return {'embeddings':[{'values':vector}]}


def assert_rejected_response(tmp_path,case):
    from agent.knowledge import gemini as m
    def transport(*args):
        if case=='429':raise m.GeminiHTTPError({'http_status':429,'provider_status':'RESOURCE_EXHAUSTED'})
        if case=='500':raise m.GeminiHTTPError({'http_status':500})
        if case=='timeout':raise TimeoutError('transport deadline')
        return invalid_response(case)
    backend,texts,_=setup_backend(tmp_path,transport=transport)
    with pytest.raises(RuntimeError,match='failed'):backend.encode(texts[:1])
    state=backend._ledger()
    assert state['requests']==7 and state['quota_units']==7 and state['reserved_unknown_tokens']==14336
    assert state['halted'] and state['events'][-1]['status']=='failed_unknown_usage'
    with pytest.raises(RuntimeError,match='halt'):backend.encode(texts[1:2])
    assert backend._ledger()['requests']==7


@pytest.mark.parametrize('case',['dimension','count','nan','inf','zero','size','usage_negative','usage_over','usage_string','index','429','500','timeout'])
def test_integrated_invalid_response_matrix(tmp_path,case):
    assert_rejected_response(tmp_path,case)


def test_mutation_control_matrix_detects_validation_bypass(tmp_path,monkeypatch):
    """Existing correct validation: deliberate bypass must defeat rejection assertion."""
    from agent.knowledge import gemini as m
    from _pytest.outcomes import Failed
    monkeypatch.setattr(m.GeminiEmbedding,'_validate',lambda self,raw,count,reserve:([[1.0]+[0.0]*767],None))
    with pytest.raises(Failed,match='DID NOT RAISE'):assert_rejected_response(tmp_path,'dimension')


def test_network_gates_socket_disabled_for_cache_and_unseen_query(tmp_path):
    from agent.knowledge import gemini as m
    backend,texts,_=setup_backend(tmp_path)
    real=m.GeminiEmbedding(tmp_path)
    assert len(real.encode([DEMO_QUERY],query=True))==1
    with pytest.raises(RuntimeError,match='disabled'):real.encode(texts[:1])
    with pytest.raises(RuntimeError,match='disabled'):real.encode(['private user query'],query=True)
    assert backend._ledger()['requests']==6


def test_http_diagnostic_redacts_key_and_submitted_text():
    from agent.knowledge import gemini as m
    key='AIza'+'a'*30;text='private synthetic example'
    raw=json.dumps({'error':{'status':'RESOURCE_EXHAUSTED','message':key+' '+text,'details':[{'reason':'RATE_LIMIT_EXCEEDED'}]}})
    diagnostic=m.safe_http_error(429,raw,[key,text])
    serialized=json.dumps(diagnostic)
    assert key not in serialized and text not in serialized
    assert diagnostic['http_status']==429 and diagnostic['reasons']==['RATE_LIMIT_EXCEEDED']


def test_live_scope_rejects_widening_wrong_grant_and_corruption(tmp_path):
    from agent.knowledge import gemini as m
    backend,texts,_=setup_backend(tmp_path);s=backend._ledger()
    scope=dict(approved=True,policy='synthetic_only',user_reply='synthetic only',full_grant_sha256=s['full_authorization']['sha256'],
        text_hashes=['c'*64],source_fingerprint='b'*64)
    before=backend.ledger_path.read_bytes()
    with pytest.raises(RuntimeError,match='subset'):m.activate_live_scope(tmp_path,scope,expected_scope_sha256=m.digest(scope))
    assert backend.ledger_path.read_bytes()==before
    scope['text_hashes']=[hashlib.sha256(texts[0].encode()).hexdigest()]
    m.activate_live_scope(tmp_path,scope,expected_scope_sha256=m.digest(scope))
    state=backend._ledger();state['current_live_scope']['source_fingerprint']='c'*64;m.atomic_json(backend.ledger_path,state)
    with pytest.raises(RuntimeError,match='integrity'):backend._ledger()
