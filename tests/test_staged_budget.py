import json,hashlib
import pytest
from eval.staged_budget import StagedBudgetGate,append_authorizations,authorization_digest
from eval.live_budget import BudgetStopped


def setup(tmp_path):
    path=tmp_path/'ledger.json'
    original=dict(max_requests=20,max_tokens=20000,known_tokens=649,calls=[dict(index=1,status='known',tokens=649)],halt_reason='thinking_disabled_not_verified')
    path.write_text(json.dumps(original))
    model=type('Model',(),{'model':'qwen3.8-27b','base':'https://dashscope.aliyuncs.com/compatible-mode/v1','enable_thinking':False,'generate':lambda self,p:dict(text='{}',finish_reason='stop',usage={'total_tokens':10,'completion_tokens_details':{}})})()
    auth=[dict(id='tier1',stage='evidence',requests=3,tokens=5000,model=model.model,endpoint=model.base,authorized_by='user declaration 2026-11-15',authorized_at='2026-11-15',condition=None),dict(id='tier2',stage='dev',requests=20,tokens=30000,model=model.model,endpoint=model.base,authorized_by='user declaration 2026-11-15',authorized_at='2026-11-15',condition='tier1_verified')]
    return path,original,model,auth


def test_missing_authorization_blocks(tmp_path):
    p,o,m,a=setup(tmp_path)
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a).generate('x')


def test_append_preserves_old_usage_halt_and_same_file(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    s=json.loads(p.read_text())
    assert all(s[k]==v for k,v in o.items())
    assert s['authorizations']==a
    with pytest.raises(BudgetStopped):append_authorizations(p,a)


def test_tampered_authorization_blocks(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    s=json.loads(p.read_text());s['authorizations'][0]['requests']=99;p.write_text(json.dumps(s))
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a).generate('x')


def test_evidence_call_same_ledger_does_not_release_dev(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    gate=StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a,output_reservation=128)
    gate.generate('x')
    s=gate.state();assert len(s['calls'])==2 and s['known_tokens']==659
    assert s['calls'][0]==o['calls'][0] and s['halt_reason']==o['halt_reason']
    assert s['calls'][-1]['stage']=='evidence'
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='dev',trusted_authorizations=a).generate('x')


def test_tier1_subcap_and_unknown_usage_stop(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    g=StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a,output_reservation=128)
    for _ in range(3):g.generate('x')
    with pytest.raises(BudgetStopped):g.generate('x')
    assert len(g.state()['calls'])==4


def test_wrong_endpoint_and_preexisting_unknown_block(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a);m.base='https://other.invalid'
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a).generate('x')
    m.base=a[0]['endpoint'];s=json.loads(p.read_text());s['calls'][0]['status']='pending';p.write_text(json.dumps(s))
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a).generate('x')


def test_positive_reasoning_rehalts_evidence_and_keeps_original_halt(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    m.generate=lambda prompt:dict(text='{}',finish_reason='stop',usage={'total_tokens':10,'completion_tokens_details':{'reasoning_tokens':2}})
    g=StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a,output_reservation=128)
    g.generate('x')
    with pytest.raises(BudgetStopped):g.generate('x')
    assert g.state()['halt_reason']==o['halt_reason'] and len(g.state()['calls'])==2


def test_unknown_stage_usage_blocks_future_requests(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    m.generate=lambda prompt:dict(text='{}',finish_reason='stop',usage={})
    g=StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a,output_reservation=128)
    g.generate('x')
    with pytest.raises(BudgetStopped):g.generate('x')
    assert g.state()['known_tokens']==649 and g.state()['calls'][-1]['status']=='unknown'


@pytest.mark.parametrize('thinking',[None,True])
def test_evidence_requires_explicit_thinking_false(tmp_path,thinking):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a);m.enable_thinking=thinking
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a).generate('x')
    assert json.loads(p.read_text())['calls']==o['calls']


def test_stage_token_subcap_blocks_before_transport(tmp_path):
    p,o,m,a=setup(tmp_path);a[0]['tokens']=140;append_authorizations(p,a)
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a,output_reservation=128).generate('x')
    assert json.loads(p.read_text())['calls']==o['calls']


def test_inconsistent_known_usage_blocks(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    s=json.loads(p.read_text());s['known_tokens']=648;p.write_text(json.dumps(s))
    with pytest.raises(BudgetStopped):StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a).generate('x')


def test_ledger_retains_transport_evidence_link(tmp_path):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    m.generate=lambda prompt:dict(text='OK',evidence_id='actual-transport',usage={'total_tokens':3})
    gate=StagedBudgetGate(m,p,stage='evidence',trusted_authorizations=a,output_reservation=128)
    gate.generate('x')
    assert gate.state()['calls'][-1]['evidence_id']=='actual-transport'


@pytest.mark.parametrize('halt',[None,'thinking_disabled_not_verified','another_halt'])
def test_dev_cannot_reach_halt_bypass_regardless_of_old_halt(tmp_path,halt):
    p,o,m,a=setup(tmp_path);append_authorizations(p,a)
    s=json.loads(p.read_text());s['halt_reason']=halt;p.write_text(json.dumps(s))
    before=p.read_bytes()
    def forbidden_transport(prompt):raise AssertionError('Dev transport must not be reached')
    m.generate=forbidden_transport
    with pytest.raises(BudgetStopped,match='Tier1 evidence not verified'):
        StagedBudgetGate(m,p,stage='dev',trusted_authorizations=a).generate('x')
    assert p.read_bytes()==before
