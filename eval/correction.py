"""Synthetic correction-fault acceptance, separately reported from question accuracy."""
from pathlib import Path
import json
from eval.gold.compute import read_dwd,compute
from eval.compare import compare_rows
from metrics.catalog import result_type

def run_correction_faults(warehouse):
    from agent.planner.execution import SemanticPlan,execute_metric
    from agent.auth import Principal
    from metrics.sql import metric_sql
    import duckdb
    cases=[json.loads(line) for line in (Path(__file__).parent/'dataset/correction.jsonl').read_text(encoding='utf-8').splitlines()]
    asof=warehouse.status()['data_as_of'];data=read_dwd(warehouse);records=[]
    for case in cases:
        p=SemanticPlan(case['metric'],case['start'],case['end'],None,asof)
        expected=compute(data,p.metric,p.start,p.end,asof)
        initial=metric_sql(p.metric,p.start,p.end,None,asof)
        fault=case['fault']
        if fault=='syntax':initial='SELECT FROM'
        elif fault=='unsafe':initial='SELECT user_id FROM dwd_orders'
        elif fault=='date_drift':initial=metric_sql(p.metric,'2026-01-02',p.end,None,asof)
        elif fault=='metric_drift':initial=metric_sql('refund_amount',p.start,p.end,None,asof)
        class FaultedBackend:
            calls=0
            def query(self,sql,**kwargs):
                self.calls+=1
                if fault=='resolution_repeated' or fault=='resolution_once' and self.calls==1:raise duckdb.BinderException('scripted synthetic unresolved view')
                return warehouse.query(sql,**kwargs)
        backend=FaultedBackend();trace=[];rows=[];error=None
        try:
            rows,_=execute_metric(initial,p,Principal('eval-correction','admin'),backend,trace,budget=1)
            behavior='answer'
        except Exception as exc:behavior='refuse';error=type(exc).__name__
        corrections=len([t for t in trace if t['step']=='self_correction'])
        passed=behavior==case['expected_behavior'] and corrections==case['expected_corrections'] and (behavior!='answer' or compare_rows(rows,expected,kind=result_type(p.metric)))
        records.append(dict(id=case['id'],fault=fault,behavior=behavior,expected_behavior=case['expected_behavior'],corrections=corrections,query_calls=backend.calls,passed=passed,error=error,trace=trace))
    return dict(label='Synthetic fault engineering checks; not model accuracy or measured real-model improvement',cases=len(records),passed=sum(r['passed'] for r in records),records=records)
