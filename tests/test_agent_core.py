from pathlib import Path
import pytest

def test_identity_filtered_retrieval_never_indexes_finance_for_content():
    from agent.retrieval import retrieve
    from agent.auth import Principal
    result=retrieve('付费总额',Principal('c','content'))
    assert all(d.get('metric')!='gross_pay' for d in result['documents'])
    assert 'gross_pay' not in result['indexed_metrics']
    assert result['backend']=='faiss-token-hash-baseline'

def test_time_parser_anchors_recent_to_snapshot():
    from agent.planner import parse_question
    p=parse_question('最近3天付费总额，按渠道', '2026-04-09')
    assert (p['start'],p['end'],p['dimension'])==('2026-04-07','2026-04-09','install_channel')


@pytest.mark.parametrize('question,start,end', [
    ('2026年1月10日的DAU是多少','2026-01-10','2026-01-10'),
    ('2026年1月9日至2026年1月10日DAU','2026-01-09','2026-01-10'),
])
def test_chinese_explicit_dates_do_not_claim_default_window(question,start,end):
    from agent.planner import parse_question
    plan=parse_question(question,'2026-01-14')
    assert (plan['start'],plan['end'],plan['defaulted'])==(start,end,False)


def test_chinese_invalid_date_is_not_defaulted():
    from agent.planner import parse_question
    with pytest.raises(ValueError):
        parse_question('2026年2月30日DAU','2026-03-14')

def test_live_llm_no_silent_mock_fallback(monkeypatch):
    from agent.llm import provider
    monkeypatch.delenv('LLM_API_KEY',raising=False)
    with pytest.raises(ValueError,match='LLM_API_KEY'):
        provider('live')
def test_engine_permission_refuses_without_query():
    from agent.engine import ask
    from agent.auth import Principal
    class Snapshot:
        def status(self): return {'data_as_of':'2026-04-09'}
        def query(self,sql): raise AssertionError('must refuse before execution')
    result=ask('付费总额',Principal('c','content'),Snapshot())
    assert result['behavior']=='refuse'
    assert result['rows']==[]

def test_engine_unknown_clarifies():
    from agent.engine import ask
    from agent.auth import Principal
    class Snapshot:
        def status(self): return {'data_as_of':'2026-04-09'}
    result=ask('效果怎么样',Principal('a','admin'),Snapshot())
    assert result['behavior']=='clarify'
    assert any(t['step']=='retrieval' for t in result['trace'])
def test_engine_uses_retrieved_definition_for_visible_template(tmp_path):
    from warehouse.engine import Warehouse
    from agent.engine import ask
    from agent.auth import Principal
    w=Warehouse(tmp_path);w.build()
    result=ask('2026-01-01 付费总额',Principal('a','admin'),w)
    resolution=next(t for t in result['trace'] if t['step']=='metric_resolution')
    assert resolution['retrieved'] is True
    retrieval=next(t for t in result['trace'] if t['step']=='retrieval')
    document=next(d for d in retrieval['documents'] if d.get('metric')=='gross_pay')
    assert document['definition']==result['definition']
def test_live_provider_applies_timeout_output_limit_and_preserves_usage(monkeypatch,tmp_path):
    import json
    from agent.llm import CompatibleLLM
    import urllib.request
    monkeypatch.setenv('LLM_ALLOW_LIVE','1');monkeypatch.setenv('LLM_BUDGET_LEDGER',str(tmp_path/'ledger.json'))
    monkeypatch.setenv('LLM_API_KEY','test-key');monkeypatch.setenv('LLM_MODEL','scripted-model');monkeypatch.setenv('LLM_TIMEOUT_SECONDS','2.5');monkeypatch.setenv('LLM_MAX_TOKENS','123')
    monkeypatch.setenv('LLM_EVIDENCE_DIR',str(tmp_path/'llm_evidence'))
    captured={}
    class Response:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,size):return json.dumps({'choices':[{'message':{'content':'{}'}}],'usage':{'prompt_tokens':12,'completion_tokens':3,'total_tokens':15}}).encode()
    def transport(request,timeout):
        captured.update(timeout=timeout,body=json.loads(request.data));return Response()
    monkeypatch.setattr(urllib.request,'urlopen',transport)
    result=CompatibleLLM().generate('parse')
    assert captured['timeout']==2.5
    assert captured['body']['max_tokens']==123
    assert result['usage']['total_tokens']==15

def test_live_provider_invalid_budget_fails_explicitly(monkeypatch):
    from agent.llm import CompatibleLLM
    import pytest
    monkeypatch.setenv('LLM_API_KEY','test');monkeypatch.setenv('LLM_MODEL','scripted');monkeypatch.setenv('LLM_TIMEOUT_SECONDS','0')
    with pytest.raises(ValueError):CompatibleLLM()
