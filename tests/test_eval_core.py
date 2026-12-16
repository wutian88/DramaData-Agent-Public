from pathlib import Path
import ast,json
from eval.compare import compare_rows

def test_comparison_semantics_null_alias_row_order_and_tolerances():
    assert compare_rows([{'amount':1.005,'channel':'b'},{'amount':3,'channel':'a'}],[{'dimension':'a','value':3},{'dimension':'b','value':1}])
    assert not compare_rows([{'value':0}],[{'value':None}])
    assert not compare_rows([{'value':1.00001}],[{'value':1}],kind='ratio')
    assert compare_rows([{'value':1.0000001}],[{'value':1}],kind='ratio')
    assert not compare_rows([{'value':1}],[{'value':2}],kind='count')

def test_gold_is_independent_and_dataset_split_complete():
    source=Path('eval/gold/compute.py').read_text(encoding='utf-8')
    tree=ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node,ast.ImportFrom): assert not (node.module or '').startswith(('agent','metrics'))
        if isinstance(node,ast.Import): assert all(not x.name.startswith(('agent','metrics')) for x in node.names)
    dev=[json.loads(l) for l in Path('eval/dataset/dev.jsonl').read_text(encoding='utf-8').splitlines()]
    assert len(dev)==28
    holdout_path=Path('eval/dataset/holdout.jsonl')
    cases=list(dev)
    if holdout_path.exists():
        holdout=[json.loads(l) for l in holdout_path.read_text(encoding='utf-8').splitlines()]
        assert len(holdout)==12
        assert not {c['id'] for c in dev}&{c['id'] for c in holdout}
        cases.extend(holdout)
    assert all(c['answer_source'] and c['expected_behavior'] in ['answer','refuse','clarify'] for c in cases)

def test_gold_recalculates_after_financial_perturbation():
    from eval.gold.compute import compute
    data={t:[] for t in ['dwd_users','dwd_activity','dwd_orders','dwd_refunds','dwd_ad_revenue','dwd_spend']}
    data['dwd_orders']=[dict(user_id='u',amount_cents=150,status='paid',dt='2026-01-01')]
    before=compute(data,'gross_pay','2026-01-01','2026-01-01','2026-01-14')
    data['dwd_orders'][0]['amount_cents']=350
    after=compute(data,'gross_pay','2026-01-01','2026-01-01','2026-01-14')
    assert before==[{'value':1.5}] and after==[{'value':3.5}]
def test_eval_runner_reports_real_cases(tmp_path):
    from eval.run_eval import run
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path/'warehouse');w.build()
    report=run(w,mode='mock',split='dev',variants=['B'],output_dir=tmp_path/'reports')
    assert report['mode']=='mock'
    assert report['variants']['B']['cases']==28
    assert report['variants']['B']['behavior_accuracy']==1
    assert report['variants']['B']['result_consistency']==1
def test_comparison_rejects_extra_columns_and_matches_duplicate_multisets():
    assert not compare_rows([{'value':1,'unexpected_sensitive_column':'secret'}],[{'value':1}])
    assert compare_rows([{'dimension':'a','value':2},{'dimension':'a','value':1}],[{'dimension':'a','value':1},{'dimension':'a','value':2}])
def test_independent_correction_fault_cases(tmp_path):
    from warehouse.engine import Warehouse
    from eval.correction import run_correction_faults
    w=Warehouse(tmp_path);w.build()
    report=run_correction_faults(w)
    assert report['cases']==6
    assert report['passed']==6,report
    assert all(r['query_calls']==0 for r in report['records'] if r['fault'] in ['unsafe','date_drift','metric_drift'])


def test_live_usage_counts_history_and_zero_call_refusal():
    from eval.run_eval import usage_for_turns
    turns=[{'trace':[{'step':'llm_intent','usage':{'prompt_tokens':10,'completion_tokens':5,'total_tokens':15}}]},
           {'trace':[{'step':'llm_intent','usage':{'prompt_tokens':20,'completion_tokens':7,'total_tokens':27}}]}]
    result=usage_for_turns(turns,'live')
    assert (result['tokens'],result['model_calls'],result['prompt_tokens'],result['completion_tokens'])==(42,2,30,12)
    no_call=usage_for_turns([{'trace':[{'step':'complete'}]}],'live')
    assert (no_call['tokens'],no_call['model_calls'],no_call['unknown_usage_calls'])==(0,0,0)


def test_live_usage_retains_unknown_call_and_does_not_double_count_parse_failure():
    from eval.run_eval import usage_for_turns
    failed=usage_for_turns([{'trace':[{'step':'llm_error'}]}],'live')
    assert failed['tokens'] is None and failed['unknown_usage_calls']==1
    parsed=usage_for_turns([{'trace':[{'step':'llm_intent','usage':{'total_tokens':15}}, {'step':'llm_error'}]}],'live')
    assert parsed['tokens']==15 and parsed['model_calls']==1 and parsed['unknown_usage_calls']==0
    guarded=usage_for_turns([{'trace':[{'step':'llm_sql_baseline','usage':{'total_tokens':16}}, {'step':'baseline_error'}]}],'live')
    assert guarded['tokens']==16 and guarded['model_calls']==1 and guarded['unknown_usage_calls']==0
