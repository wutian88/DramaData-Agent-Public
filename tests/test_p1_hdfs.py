"""P1 native EXPLAIN/runtime coverage against the published smoke snapshot."""
import os
from pathlib import Path
import pytest
from warehouse.engine import Warehouse
from metrics.sql import metric_sql
from agent.guard import validate_sql
from agent.auth import Principal

pytestmark=pytest.mark.skipif(os.getenv('RUN_HDFS_INTEGRATION')!='1',reason='Explicit P1 native gate')


def test_immature_retention_all_dimensions_survives_native_preflight():
    warehouse=Warehouse(Path(os.getenv('WAREHOUSE_ROOT','data/warehouse')),storage='hdfs')
    with warehouse.read_snapshot() as view:
        latest=view.query("SELECT MAX(install_date) AS dt FROM dwd_users",timeout=60)[0]['dt']
        queries=[validate_sql(metric_sql('retention_d7',latest,latest,dimension,latest),Principal('p1','admin')) for dimension in [None,'install_channel','install_campaign','dt']]
        rows=view.query_many(queries,timeout=120,max_rows=100,guarded=True)
        assert all(group and all(row['value'] is None for row in group) for group in rows)
        print({'p1_immature_native_preflight':rows})


def test_seven_p1_metrics_and_mixed_retention_match_independent_dwd_gold():
    from datetime import date,timedelta
    from warehouse.clean import SCHEMAS
    from eval.gold.m21 import compute
    warehouse=Warehouse(Path(os.getenv('WAREHOUSE_ROOT','data/warehouse')),storage='hdfs')
    with warehouse.read_snapshot() as view:
        tables=list(SCHEMAS)
        dwd=view.query_many(['SELECT * FROM '+t for t in tables],timeout=120,max_rows=100000)
        data=dict(zip(tables,dwd));as_of=view.status()['data_as_of']
        dates=sorted({u['install_date'] for u in data['dwd_users']})
        start=dates[0];end=(date.fromisoformat(start)+timedelta(days=1)).isoformat()
        assert (date.fromisoformat(end)+timedelta(days=7)).isoformat()<=as_of
        cases=[]
        dimensions=[None,'dt','install_channel','install_campaign']
        metrics=['play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7']
        for metric in metrics:
            cases.extend((metric,start,end,d,as_of,'mature_short') for d in dimensions)
            lag={'retention_d7':7,'roi_d7':6}.get(metric,0)
            cap={'retention_d7':86,'roi_d7':87}.get(metric,93)
            full_end=date.fromisoformat(as_of)-timedelta(days=lag)
            full_start=max(date.fromisoformat(start),full_end-timedelta(days=cap-1))
            assert full_start<=full_end,(metric,'No observable mature interval',as_of)
            cases.extend((metric,full_start.isoformat(),full_end.isoformat(),d,as_of,'mature_full') for d in dimensions)
        # Historical observation cutoff inside this same immutable snapshot:
        # earliest cohorts are mature, latest cohort is still immature.
        mixed_as_of=(date.fromisoformat(dates[-1])+timedelta(days=6)).isoformat()
        assert start<dates[-1] and mixed_as_of<=as_of
        cases.extend(('retention_d7',start,dates[-1],d,mixed_as_of,'mixed') for d in dimensions)
        queries=[validate_sql(metric_sql(m,s,e,d,a),Principal('p1','admin')) for m,s,e,d,a,_ in cases]
        actual=view.query_many(queries,timeout=120,max_rows=100,max_bytes=1000000,guarded=True)
        assert len(actual)==len(cases)
        non_null_mature=set()
        for case,rows in zip(cases,actual):
            metric,s,e,dimension,cutoff,mode=case
            expected=compute(data,metric,s,e,cutoff,dimension)
            rows=sorted(rows,key=lambda row:str(row.get('dimension')))
            print({'p1_native_case':{'metric':metric,'dimension':dimension,'mode':mode,'start':s,'end':e,'as_of':cutoff},
                   'actual':{'rows':len(rows),'non_null_rows':sum(r['value'] is not None for r in rows),'first3':rows[:3]},
                   'gold':{'rows':len(expected),'non_null_rows':sum(r['value'] is not None for r in expected),'first3':expected[:3]}},flush=True)
            assert len(rows)==len(expected),case
            for got,want in zip(rows,expected):
                if dimension:assert got['dimension']==want['dimension'],case
                if want['value'] is None:assert got['value'] is None,case
                else:assert got['value']==pytest.approx(want['value'],rel=1e-8,abs=1e-9),case
            if mode.startswith('mature_') and rows and any(r['value'] is not None for r in rows):
                non_null_mature.add((metric,mode))
            if mode=='mixed' and dimension=='dt':
                assert any(r['value'] is None for r in rows) and any(r['value'] is not None for r in rows)
        missing=[(m,mode) for m in metrics for mode in ['mature_short','mature_full'] if (m,mode) not in non_null_mature]
        if missing:
            reason={'reason':'No nonempty/non-NULL mature dimension in this published smoke snapshot; independent comparison alone is insufficient',
                    'missing':missing,'dwd_rows':{t:len(r) for t,r in data.items()},'snapshot':view.status()['version']}
            print({'p1_non_null_failure_reason':reason},flush=True)
            pytest.fail(str(reason))
        print({'p1_native_independent_gold_cases':len(cases),'metrics':7,'dimensions':4,'mature_non_null_checks':sorted(non_null_mature),'retention_mixed_historical_cutoff':mixed_as_of,'snapshot':view.status()['version']},flush=True)
