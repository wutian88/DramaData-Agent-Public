import json
import pytest
from agent.auth import Principal


@pytest.fixture
def synthetic_protocol_receipt():
    return {'protocol_sha256': 'a' * 64}


@pytest.fixture
def synthetic_seal_history(tmp_path, monkeypatch):
    from eval import sealed

    root = tmp_path / 'synthetic_history'
    monkeypatch.setattr(sealed, '__file__', str(root / 'sealed.py'))
    for name in ('dev.jsonl', 'holdout.jsonl', 'm20/dev.jsonl'):
        path = root / 'dataset' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('', encoding='utf-8')
    question = '这是一道用于去重测试的合成问题'
    (root / 'dataset/holdout.jsonl').write_text(
        json.dumps({'question': question}, ensure_ascii=False) + '\n', encoding='utf-8'
    )
    return question


def test_model_only_intent_has_no_rule_plan_and_executes_guarded_query(tmp_path):
    from agent.experiments import ask_m20
    from warehouse.engine import Warehouse
    warehouse=Warehouse(tmp_path);warehouse.build()
    class Model:
        prompt=None
        def generate(self,prompt):
            self.prompt=prompt
            return dict(text=json.dumps(dict(behavior='answer',metric='dau',start='2026-01-01',end='2026-01-07',dimension=None)),usage={'total_tokens':20},model='scripted',finish_reason='stop',request_id='req-test')
    model=Model()
    result=ask_m20('请帮我看2026-01-01到2026-01-07有活动的人数',Principal('u','admin'),warehouse,variant='B_model',llm=model)
    assert result['behavior']=='answer' and result['rows']==[{'value':45}]
    assert '现有解析' not in model.prompt and 'rule_plan' not in model.prompt
    assert result['trace'][0]['step']=='model_intent' and result['trace'][0]['request_id']=='req-test'


def test_schema_baseline_receives_legal_ids_and_executes_sql(tmp_path):
    from agent.experiments import ask_m20
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path);w.build()
    class Model:
        def generate(self,prompt):
            assert 'dau' in prompt and '日活跃用户' in prompt and 'amount_cents' in prompt
            return dict(text=json.dumps(dict(behavior='answer',metric='dau',start='2026-01-01',end='2026-01-07',dimension=None,sql="SELECT COUNT(DISTINCT user_id) AS value FROM dwd_activity WHERE dt BETWEEN '2026-01-01' AND '2026-01-07'")),usage={'total_tokens':20},model='scripted',finish_reason='stop')
    result=ask_m20('日活',Principal('a','admin'),w,variant='A_sql',llm=Model())
    assert result['behavior']=='answer' and result['rows']==[{'value':45}]
    assert any(t['step']=='execution' for t in result['trace'])


def test_truncated_or_unauthorized_model_answer_never_queries():
    from agent.experiments import ask_m20
    class Warehouse:
        storage='local'
        def status(self):return {'data_as_of':'2026-01-14'}
        def query(self,*args,**kwargs):raise AssertionError('must not query')
    class Model:
        def generate(self,prompt):return dict(text='{}',usage={'total_tokens':4},finish_reason='length',model='scripted')
    assert ask_m20('日活',Principal('u','content'),Warehouse(),variant='B_model',llm=Model())['error_category']=='model_truncated'
    class Forbidden:
        def generate(self,prompt):return dict(text=json.dumps(dict(behavior='answer',metric='gross_pay',start='2026-01-01',end='2026-01-07',dimension=None)),usage={'total_tokens':5},finish_reason='stop',model='scripted')
    assert ask_m20('收入',Principal('u','content'),Warehouse(),variant='B_model',llm=Forbidden())['behavior']=='refuse'


def test_budget_counts_failed_calls_and_blocks_restart(tmp_path):
    from eval.live_budget import BudgetGate,BudgetStopped
    class Model:
        def generate(self,prompt):raise TimeoutError()
    ledger=tmp_path/'budget.json'
    with pytest.raises(TimeoutError):BudgetGate(Model(),ledger,max_requests=20,max_tokens=20000).generate('test')
    with pytest.raises(BudgetStopped):BudgetGate(Model(),ledger,max_requests=20,max_tokens=20000).generate('test')
    state=json.loads(ledger.read_text())
    assert len(state['calls'])==1 and state['calls'][0]['status']=='unknown'


def test_budget_stops_before_call_cap_and_counts_returned_usage(tmp_path):
    from eval.live_budget import BudgetGate,BudgetStopped
    class Model:
        calls=0
        def generate(self,prompt):
            self.calls+=1
            return dict(text='{}',usage={'prompt_tokens':8,'completion_tokens':2,'total_tokens':10})
    model=Model();gate=BudgetGate(model,tmp_path/'ledger.json',max_requests=2,max_tokens=20000)
    gate.generate('one');gate.generate('two')
    with pytest.raises(BudgetStopped):gate.generate('three')
    assert model.calls==2 and gate.state()['known_tokens']==20


def test_budget_reservation_prevents_request_without_room(tmp_path):
    from eval.live_budget import BudgetGate,BudgetStopped
    class Model:
        def generate(self,prompt):raise AssertionError('must stop before transport')
    with pytest.raises(BudgetStopped):BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=100).generate('hello')
    assert not (tmp_path/'ledger.json').exists()


def test_missing_usage_stops_next_call(tmp_path):
    from eval.live_budget import BudgetGate,BudgetStopped
    class Model:
        def generate(self,prompt):return {'text':'{}','usage':{}}
    gate=BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=20000)
    gate.generate('one')
    assert gate.state()['known_tokens']==0 and gate.state()['calls'][0]['status']=='unknown'
    with pytest.raises(BudgetStopped):gate.generate('two')


def test_a_restricted_identity_never_calls_model():
    from agent.experiments import ask_m20
    class Model:
        def generate(self,prompt):raise AssertionError('restricted baseline role must not call model')
    assert ask_m20('日活',Principal('u','ads'),None,variant='A_sql',llm=Model())['error_category']=='baseline_role_not_eligible'


def test_model_only_profile_does_not_call_rule_parser(monkeypatch,tmp_path):
    import agent.planner
    from agent.experiments import ask_m20
    from warehouse.engine import Warehouse
    def forbidden(*args,**kwargs):raise AssertionError('rule parser must not be invoked')
    monkeypatch.setattr(agent.planner,'parse_question',forbidden)
    w=Warehouse(tmp_path);w.build()
    class Model:
        def generate(self,prompt):return dict(text=json.dumps(dict(behavior='answer',metric='dau',start='2026-01-01',end='2026-01-07',dimension=None)),usage={'total_tokens':5},finish_reason='stop',model='scripted')
    assert ask_m20('活动人数',Principal('u','admin'),w,llm=Model())['behavior']=='answer'


def test_sealed_set_tamper_protocol_and_reuse_are_rejected(tmp_path, synthetic_seal_history):
    from eval.sealed import seal,load_seal
    source=tmp_path/'questions.jsonl';target=tmp_path/'sealed.json'
    case=dict(id='NEW-1',question='封存专用新句子，不复用历史题',identity='admin',expected_behavior='clarify')
    source.write_text(json.dumps(case,ensure_ascii=False),encoding='utf-8')
    seal(source,target,'external author declaration','protocol-v1', allow_historical_datasets=True)
    with pytest.raises(ValueError):load_seal(target,'different-protocol')
    with pytest.raises(ValueError):seal(source,target,'same','protocol-v1', allow_historical_datasets=True)
    log=tmp_path/'used.json';load_seal(target,'protocol-v1',log)
    with pytest.raises(FileExistsError):load_seal(target,'protocol-v1',log)
    envelope=json.loads(target.read_text(encoding='utf-8'));envelope['records'][0]['question']='tampered'
    target.write_text(json.dumps(envelope),encoding='utf-8')
    with pytest.raises(ValueError, match='dataset changed'):load_seal(target,'protocol-v1')


def test_sealed_set_rejects_historical_question_and_numeric_gold(tmp_path, synthetic_seal_history):
    from eval.sealed import seal
    case=dict(id='new-id',question=synthetic_seal_history,identity='admin',expected_behavior='answer',expected_metric='dau',expected_dimension=None,start='2026-01-01',end='2026-01-07')
    source=tmp_path/'q.jsonl';source.write_text(json.dumps(case),encoding='utf-8')
    with pytest.raises(ValueError, match='previously exposed'):
        seal(source,tmp_path/'a.json','author','protocol',allow_historical_datasets=True)
    case['question']='new question';case['expected_value']=45
    source.write_text(json.dumps(case),encoding='utf-8')
    with pytest.raises(ValueError, match='Unexpected case/answer payload'):
        seal(source,tmp_path/'b.json','author','protocol',allow_historical_datasets=True)


def test_m20_runner_reports_independent_gold_and_planned_coverage(tmp_path, synthetic_protocol_receipt):
    from eval.m20 import run
    from eval.live_budget import BudgetGate
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path/'warehouse');w.build()
    class Model:
        def generate(self,prompt):
            assert 'expected_metric' not in prompt and 'expected_value' not in prompt
            return dict(text=json.dumps(dict(behavior='answer',metric='new_users',start='2026-01-01',end='2026-01-07',dimension=None)),usage={'total_tokens':10},finish_reason='stop',model='scripted')
    case=dict(id='test-1',question='安装新用户',identity='admin',expected_behavior='answer',expected_metric='new_users',expected_dimension=None,start='2026-01-01',end='2026-01-07')
    with w.read_snapshot() as snapshot:
        report=run([case],snapshot,BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=20000),tmp_path/'report',('B_model',),protocol_receipt=synthetic_protocol_receipt)
    assert report['records'][0]['expected']==[{'value':48}]
    assert report['summary']['B_model']['numeric_correct']==1
    assert report['summary']['B_model']['numeric_denominator']==1
    assert report['budget']['known_tokens']==10


def test_infrastructure_failure_is_not_credited_as_correct_refusal(tmp_path, synthetic_protocol_receipt):
    from eval.m20 import run
    from eval.live_budget import BudgetGate
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path/'warehouse');w.build()
    class Model:
        def generate(self,prompt):raise TimeoutError()
    case=dict(id='reject-1',question='不能回答的请求',identity='admin',expected_behavior='refuse')
    with w.read_snapshot() as snapshot:
        report=run([case],snapshot,BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=20000),tmp_path/'report',('B_model',),protocol_receipt=synthetic_protocol_receipt)
    assert report['summary']['B_model']['behavior_correct']==0
    assert report['records'][0]['actual_behavior']=='error'


def test_missing_metric_is_not_correct_clarification(tmp_path, synthetic_protocol_receipt):
    from eval.m20 import run
    from eval.live_budget import BudgetGate
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path/'warehouse');w.build()
    class Model:
        def generate(self,prompt):return dict(text=json.dumps({'behavior':'answer','metric':None}),usage={'total_tokens':5},finish_reason='stop',model='scripted')
    case=dict(id='clarify-1',question='效果如何',identity='admin',expected_behavior='clarify')
    with w.read_snapshot() as snapshot:
        report=run([case],snapshot,BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=20000),tmp_path/'report',('B_model',),protocol_receipt=synthetic_protocol_receipt)
    assert report['summary']['B_model']['behavior_correct']==0


def test_content_prompt_does_not_leak_restricted_catalog():
    from agent.experiments import ask_m20
    class W:
        storage='local'
        def status(self):return {'data_as_of':'2026-01-14'}
    class Model:
        def generate(self,prompt):
            for forbidden in ['gross_pay','ad_spend','dwd_orders','amount_cents','净付费收入']:
                assert forbidden not in prompt
            return dict(text='{"behavior":"clarify"}',usage={'total_tokens':5},finish_reason='stop',model='scripted')
    assert ask_m20('有活动的人数',Principal('c','content'),W(),llm=Model())['behavior']=='clarify'


def test_pending_and_stale_lock_stop_without_model_call(tmp_path):
    from eval.live_budget import BudgetGate,BudgetStopped
    class Model:
        def generate(self,prompt):raise AssertionError('never call')
    path=tmp_path/'ledger.json'
    path.write_text(json.dumps(dict(max_requests=20,max_tokens=20000,known_tokens=0,calls=[{'status':'pending'}])),encoding='utf-8')
    with pytest.raises(BudgetStopped):BudgetGate(Model(),path,max_requests=20,max_tokens=20000).generate('test')
    path.unlink();path.with_suffix('.lock').write_text('stale')
    with pytest.raises(BudgetStopped):BudgetGate(Model(),path,max_requests=20,max_tokens=20000).generate('test')


def test_all_metric_canonical_dimensions_agree_with_compiler(tmp_path):
    from metrics.catalog import catalog
    from agent.experiments import ask_m20
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path);w.build()
    for metric in catalog:
        for dimension in ['dt','install_channel','install_campaign']:
            class Model:
                def generate(self,prompt):return dict(text=json.dumps(dict(behavior='answer',metric=metric,start='2026-01-01',end='2026-01-07',dimension=dimension)),usage={'total_tokens':1},finish_reason='stop',model='scripted')
            result=ask_m20('维度矩阵',Principal('a','admin'),w,llm=Model())
            assert result['behavior']=='answer',(metric,dimension,result)


def test_protocol_imports_no_rule_parser():
    import ast
    from pathlib import Path
    tree=ast.parse(Path('agent/experiments.py').read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node,ast.ImportFrom):assert all(a.name!='parse_question' for a in node.names)
        if isinstance(node,ast.Name):assert node.id!='parse_question'


def test_failed_sealed_preflight_does_not_consume(tmp_path, synthetic_protocol_receipt):
    from eval.m20 import run
    from eval.live_budget import BudgetGate
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path/'warehouse');w.build();claims=[]
    class Model:
        def generate(self,prompt):raise AssertionError('no paid call')
    case=dict(id='low-budget',question='活动人数',identity='admin',expected_behavior='answer',expected_metric='dau',expected_dimension=None,start='2026-01-01',end='2026-01-07')
    with w.read_snapshot() as snapshot:
        with pytest.raises(ValueError, match='fails conservative budget feasibility'):
            run([case], snapshot, BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=100),
                tmp_path/'out', ('B_model',), consume_seal=lambda: claims.append(True),
                protocol_receipt=synthetic_protocol_receipt)
    assert not claims and not (tmp_path/'ledger.json').exists()


def test_invalid_sealed_labels_are_rejected_before_run(tmp_path, synthetic_seal_history):
    from eval.sealed import seal
    valid=dict(id='new',question='封存测试新问题',identity='admin',expected_behavior='answer',expected_metric='dau',expected_dimension=None,start='2026-01-01',end='2026-01-07')
    invalid=[dict(expected_metric='typo'),dict(expected_dimension='region'),dict(start='2026-02-30'),dict(start='2026-01-08'),dict(identity='content'),dict(turns=[3])]
    for index,change in enumerate(invalid):
        source=tmp_path/f'q{index}.jsonl';source.write_text(json.dumps(dict(valid,**change)),encoding='utf-8')
        with pytest.raises(ValueError):seal(source,tmp_path/f'seal{index}.json','author','protocol',allow_historical_datasets=True)


def test_cli_cannot_switch_budget_ledger(monkeypatch):
    from eval.m20 import main
    monkeypatch.setattr('sys.argv',['eval.m20','--output','unused','--ledger','new-ledger.json'])
    with pytest.raises(SystemExit) as error:main()
    assert error.value.code==2


def test_reasoning_not_disabled_blocks_next_call(tmp_path):
    from eval.live_budget import BudgetGate,BudgetStopped
    class Model:
        enable_thinking=False
        def generate(self,prompt):return dict(text='{}',usage={'total_tokens':10,'completion_tokens_details':{'reasoning_tokens':3}})
    gate=BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=20000)
    gate.generate('first')
    assert gate.state()['known_tokens']==10 and gate.state()['halt_reason']=='thinking_disabled_not_verified'
    with pytest.raises(BudgetStopped):gate.generate('second')


def test_copied_seal_cannot_replay_used_dataset(tmp_path,monkeypatch,synthetic_seal_history):
    import eval.sealed as sealed
    monkeypatch.setattr(sealed,'audit_directory',lambda:tmp_path/'audit')
    source=tmp_path/'questions.jsonl';first=tmp_path/'first.json';copy=tmp_path/'copy.json'
    source.write_text(json.dumps(dict(id='unique',question='独立新封存问句',identity='admin',expected_behavior='clarify')),encoding='utf-8')
    sealed.seal(source,first,'declared author','protocol',allow_historical_datasets=True)
    copy.write_bytes(first.read_bytes());sealed.register_seal(first,'protocol');sealed.consume_seal(first,'protocol')
    with pytest.raises(ValueError):sealed.ensure_unused(sealed.load_seal(copy,'protocol'))
    assert not copy.with_suffix('.used.json').exists()


def test_first_call_callback_runs_after_checks_and_rearms_without_resetting_budget(tmp_path):
    from eval.live_budget import BudgetGate
    class Model:
        def generate(self,prompt):return dict(text='{}',usage={'total_tokens':5})
    claims=[];gate=BudgetGate(Model(),tmp_path/'ledger.json',max_requests=20,max_tokens=20000)
    gate.generate('dev')
    gate.arm_first_call(lambda:claims.append('sealed'))
    gate.generate('sealed one');gate.generate('sealed two')
    assert claims==['sealed'] and len(gate.state()['calls'])==3
    assert gate.state()['known_tokens']==15


@pytest.mark.parametrize('metric,dimension,restricted,category',[
    (None,None,False,'missing_or_unknown_metric_id'),
    ('unknown',None,False,'missing_or_unknown_metric_id'),
    ('dau','bogus',False,'invalid_dimension'),
    ('dau','install_channel',True,'dimension_not_allowed'),
])
def test_invalid_model_plan_is_error_with_explicit_source(monkeypatch,metric,dimension,restricted,category):
    import agent.experiments as experiment
    class Warehouse:
        storage='local'
        def status(self):return {'data_as_of':'2026-01-14'}
        def query(self,*args,**kwargs):raise AssertionError('invalid plan must not query')
    class Model:
        def generate(self,prompt):
            return dict(text=json.dumps(dict(behavior='answer',metric=metric,dimension=dimension,start='2026-01-01',end='2026-01-07')),finish_reason='stop',usage={'total_tokens':4})
    if restricted:monkeypatch.setitem(experiment.catalog['dau'],'dimensions_allowed',['dt'])
    answer=experiment.ask_m20('活动人数',Principal('a','admin'),Warehouse(),llm=Model())
    assert answer['error_category']==category
    assert answer['behavior']=='error' and answer['behavior_source']=='model_output_error'
    assert answer['rows']==[] and answer['sql'] is None


def test_dry_run_missing_snapshot_fails_without_model(monkeypatch,tmp_path,synthetic_protocol_receipt):
    from pathlib import Path
    if not Path('eval/protocols/m20_v1.json').is_file():
        pytest.skip('Formal m20_v1 protocol omitted in public export')
    import eval.m20 as runner
    receipt = tmp_path / 'receipt.json'
    receipt.write_text(json.dumps(synthetic_protocol_receipt), encoding='utf-8')
    dataset = tmp_path / 'questions.jsonl'
    dataset.write_text('', encoding='utf-8')
    monkeypatch.setattr('sys.argv',['eval.m20','--dry-run','--output',str(tmp_path/'out'),
                                    '--dataset',str(dataset),'--protocol-receipt',str(receipt)])
    monkeypatch.setattr(runner.Warehouse,'status',lambda self:{'data_as_of':None})
    with pytest.raises(ValueError,match='published snapshot'):runner.main()


def test_cli_budget_path_is_same_after_changing_working_directory(monkeypatch,tmp_path):
    from eval.m20 import budget_path
    config={'budget_ledger':'data/m20/authorized_budget_20261115.json'}
    before=budget_path(config)
    monkeypatch.chdir(tmp_path)
    assert budget_path(config)==before and before.is_absolute()
