import json
import pytest


@pytest.fixture(autouse=True)
def _enable_test_live_gate(monkeypatch, tmp_path):
    monkeypatch.setenv('LLM_ALLOW_LIVE', '1')
    monkeypatch.setenv('LLM_BUDGET_LEDGER', str(tmp_path / 'test_ledger.json'))
    monkeypatch.setenv('LLM_BUDGET_MAX_REQUESTS', '20')
    monkeypatch.setenv('LLM_BUDGET_MAX_TOKENS', '20000')


def test_provider_metadata_and_explicit_thinking_switch(monkeypatch,tmp_path):
    from agent.llm import CompatibleLLM
    import urllib.request
    monkeypatch.setenv('LLM_API_KEY','test-only');monkeypatch.setenv('LLM_MODEL','scripted')
    monkeypatch.setenv('LLM_ENABLE_THINKING','false')
    monkeypatch.setenv('LLM_EVIDENCE_DIR',str(tmp_path/'llm_evidence'))
    class Response:
        headers={'x-request-id':'provider-request'}
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,size):return json.dumps({'id':'completion-not-request','choices':[{'finish_reason':'stop','message':{'content':'{}','reasoning_content':'not logged'}}],'usage':{'total_tokens':10}}).encode()
    def transport(req,timeout):
        assert json.loads(req.data)['enable_thinking'] is False
        return Response()
    monkeypatch.setattr(urllib.request,'urlopen',transport)
    result=CompatibleLLM().generate('test')
    assert result['request_id']=='provider-request' and result['completion_id']=='completion-not-request'
    assert result['finish_reason']=='stop' and 'reasoning_content' not in result
    monkeypatch.setenv('LLM_ENABLE_THINKING','FALSE')
    with pytest.raises(ValueError):CompatibleLLM()



def test_http_error_keeps_safe_id_without_provider_body(monkeypatch,tmp_path):
    import urllib.request,urllib.error,io
    from agent.llm import CompatibleLLM,LLMHTTPError
    monkeypatch.setenv('LLM_API_KEY','test-only');monkeypatch.setenv('LLM_MODEL','scripted')
    monkeypatch.setenv('LLM_EVIDENCE_DIR',str(tmp_path/'llm_evidence'))
    def transport(*args,**kwargs):
        raise urllib.error.HTTPError('https://example.invalid',429,'rate limit',{'x-request-id':'error-id'},io.BytesIO(b'sensitive provider body'))
    monkeypatch.setattr(urllib.request,'urlopen',transport)
    with pytest.raises(LLMHTTPError) as error:CompatibleLLM().generate('test')
    assert error.value.request_id=='error-id' and error.value.status_code==429
    assert 'sensitive' not in str(error.value) and 'test-only' not in str(error.value)


def test_actual_transport_evidence_redacts_key_prompt_and_survives_http_failure(monkeypatch,tmp_path):
    import urllib.request,urllib.error,io
    from agent.llm import CompatibleLLM,LLMHTTPError
    monkeypatch.setenv('LLM_API_KEY','secret-key-never-log')
    monkeypatch.setenv('LLM_MODEL','scripted')
    monkeypatch.setenv('LLM_ENABLE_THINKING','false')
    monkeypatch.setenv('LLM_EVIDENCE_DIR',str(tmp_path))
    def transport(request,timeout):
        saved=list(tmp_path.glob('*.request.json'))
        assert len(saved)==1, 'Evidence must exist before transport'
        evidence=json.loads(saved[0].read_text())
        assert evidence['body_parameters']['enable_thinking'] is False
        assert evidence['body_parameters']['max_tokens']==json.loads(request.data)['max_tokens']
        assert 'messages' not in evidence['body_parameters']
        raise urllib.error.HTTPError(request.full_url,429,'limited',{'x-request-id':'request-429'},io.BytesIO(b'secret response'))
    monkeypatch.setattr(urllib.request,'urlopen',transport)
    with pytest.raises(LLMHTTPError):CompatibleLLM().generate('private prompt never log')
    saved=''.join(p.read_text() for p in tmp_path.glob('*.json'))
    for forbidden in ('secret-key-never-log','private prompt never log','secret response','Authorization'):
        assert forbidden not in saved
    assert 'request-429' in saved


def test_malformed_success_keeps_request_id_and_safe_evidence(monkeypatch,tmp_path):
    import urllib.request
    from agent.llm import CompatibleLLM
    monkeypatch.setenv('LLM_API_KEY','secret-malformed-key');monkeypatch.setenv('LLM_MODEL','scripted')
    monkeypatch.setenv('LLM_EVIDENCE_DIR',str(tmp_path))
    class Response:
        headers={'x-request-id':'malformed-request'}
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,size):return b'{"usage":{"total_tokens":4}}'
    monkeypatch.setattr(urllib.request,'urlopen',lambda *a,**k:Response())
    with pytest.raises(Exception) as error:CompatibleLLM().generate('private malformed prompt')
    outcome=json.loads(next(tmp_path.glob('*.outcome.json')).read_text())
    assert outcome['request_id']=='malformed-request'
    assert error.value.request_id=='malformed-request'
    assert 'private malformed prompt' not in json.dumps(outcome)


def test_result_links_to_actual_request_evidence(monkeypatch,tmp_path):
    import urllib.request
    from agent.llm import CompatibleLLM
    monkeypatch.setenv('LLM_API_KEY','test-only');monkeypatch.setenv('LLM_MODEL','scripted')
    monkeypatch.setenv('LLM_EVIDENCE_DIR',str(tmp_path))
    class Response:
        headers={}
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,size):return b'{"choices":[{"message":{"content":"OK"},"finish_reason":"stop"}],"usage":{"total_tokens":4}}'
    monkeypatch.setattr(urllib.request,'urlopen',lambda *a,**k:Response())
    result=CompatibleLLM().generate('test')
    request=json.loads((tmp_path/(result['evidence_id']+'.request.json')).read_text())
    assert set(request['top_level_keys'])=={'model','messages','temperature','max_tokens'}


@pytest.mark.parametrize('failure',['http','timeout','transport','json','list','null','string'])
def test_every_failed_transport_or_response_links_safe_evidence(monkeypatch,tmp_path,failure):
    import urllib.request,urllib.error,io
    from agent.llm import CompatibleLLM
    monkeypatch.setenv('LLM_API_KEY','secret-failure-key');monkeypatch.setenv('LLM_MODEL','scripted')
    monkeypatch.setenv('LLM_EVIDENCE_DIR',str(tmp_path))
    class Response:
        headers={'x-request-id':'shape-request'}
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,size):return {'json':b'not json','list':b'[]','null':b'null','string':b'"wrong shape"'}[failure]
    def transport(*args,**kwargs):
        if failure=='http':raise urllib.error.HTTPError('https://example.invalid',429,'limited',{'x-request-id':'http-request'},io.BytesIO(b'private provider body'))
        if failure=='timeout':raise TimeoutError('private timeout details')
        if failure=='transport':raise urllib.error.URLError('private transport details')
        return Response()
    monkeypatch.setattr(urllib.request,'urlopen',transport)
    with pytest.raises(Exception) as error:CompatibleLLM().generate('private failure prompt')
    evidence_id=error.value.evidence_id
    assert (tmp_path/(evidence_id+'.request.json')).exists()
    outcome=json.loads((tmp_path/(evidence_id+'.outcome.json')).read_text())
    assert outcome['id']==evidence_id
    if failure in ['json','list','null','string']:assert error.value.request_id=='shape-request'
    assert not isinstance(error.value,AttributeError)
    for secret in ['secret-failure-key','private failure prompt','private provider body','private timeout details','private transport details']:
        assert secret not in str(error.value)
        assert secret not in json.dumps(outcome)
