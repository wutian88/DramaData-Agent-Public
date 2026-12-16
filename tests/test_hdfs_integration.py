from metrics.catalog import result_type,LEGACY_IDS
"""Mandatory HDFS gate; default unit suite stays network-free.

Run: RUN_HDFS_INTEGRATION=1 python -m pytest tests/test_hdfs_integration.py -s -v
"""
import os
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from agent.api import create_app
from warehouse.engine import Warehouse
from simulator.generate import generate_raw

pytestmark = pytest.mark.skipif(os.getenv('RUN_HDFS_INTEGRATION')!='1',reason='Explicit HDFS integration gate only')


def test_hdfs_failed_quality_preserves_api_answer_and_candidate_can_publish(tmp_path):
    root=Path(os.getenv('HDFS_TEST_ROOT',str(tmp_path)))
    w=Warehouse(root,storage='hdfs')
    raw=generate_raw(profile='smoke')
    w.build(raw=raw,batch_id='integration-good-A')
    headers={'Authorization':'Bearer demo-admin'}
    with TestClient(create_app(root=root,storage='hdfs')) as client:
        def request():
            response=client.post('/ask',headers=headers,json={'question':'付费总额'})
            assert response.status_code==200,response.text
            return response.json()
        before=request()
        expected=sum(o['amount_cents'] for o in raw['fact_order'] if o['status'] in ('paid','refunded') and before['plan']['start']<=o['dt']<=before['plan']['end'])/100
        assert before['rows']==[{'value':expected}] and expected==1050.0
        assert before['behavior']=='answer',before
        assert before['rows'] and before['published_batch']=='integration-good-A'
        order=next(o for o in raw['fact_order'] if o['status']=='paid' and o['dt']>=before['plan']['start'])
        order['amount_cents']+=12345
        with pytest.raises(ValueError,match='quality gate failed.*injected_failure'):
            w.build(raw=raw,batch_id='integration-bad-B',fail_quality=True)
        assert w.current_batch()=='integration-good-A'
        after=request()
        assert after['behavior']=='answer',after
        assert after['rows']==before['rows']
        assert after['published_batch']==before['published_batch']
        assert after['data_as_of']==before['data_as_of']
        w.build(raw=raw,batch_id='integration-good-B')
        promoted=request()
        assert promoted['behavior']=='answer',promoted
        assert promoted['rows']==[{'value':expected+123.45}]
        assert abs(promoted['rows'][0]['value']-before['rows'][0]['value']-123.45)<1e-9
        assert promoted['published_batch']=='integration-good-B'
        print({'storage':'hdfs','old':before['rows'],'failed_quality':after['rows'],'new':promoted['rows'],'data_as_of':after['data_as_of']})


def test_hdfs_twelve_metrics_match_independent_live_dwd_gold():
    from metrics.catalog import catalog
    from metrics.sql import metric_sql
    from agent.guard import validate_sql
    from agent.auth import Principal
    from eval.gold.compute import compute
    from eval.compare import compare_rows
    root=Path(os.getenv('WAREHOUSE_ROOT','data/warehouse'))
    w=Warehouse(root,storage='hdfs')
    assert w.current_batch(),'Run HDFS pipeline before integration gate'
    names=['dwd_users','dwd_activity','dwd_orders','dwd_refunds','dwd_ad_revenue','dwd_spend']
    with w.read_snapshot() as snapshot:
        # Both batches run against one immutable native HDFS snapshot.
        source_rows=snapshot.query_many(['SELECT * FROM '+n for n in names],timeout=60)
        data=dict(zip(names,source_rows))
        asof=snapshot.status()['data_as_of']
        cases=[(metric,dimension,'2026-01-01','2026-01-07') for metric in (n for n in catalog if n in LEGACY_IDS) for dimension in [None,'channel','dt']]
        cases += [(metric,'dt','2026-01-01','2026-01-14') for metric in ['retention_d1','roas_d7']]
        cases += [(metric,dimension,'2026-01-14','2026-01-14') for metric in ['retention_d1','roas_d7'] for dimension in [None,'channel','dt']]
        cases += [(metric,dimension,'2026-01-01','2026-01-14') for metric in ['retention_d1','roas_d7'] for dimension in [None,'channel']]
        cases += [('roas_d7',dimension,'2026-01-01','2026-01-10') for dimension in [None,'channel']]
        sqls=[validate_sql(metric_sql(metric,start,end,dimension,asof),Principal('hdfs-gate','admin')) for metric,dimension,start,end in cases]
        actual=snapshot.query_many(sqls,timeout=60,max_rows=100,max_bytes=1000000,guarded=True)
        for (metric,dimension,start,end),rows in zip(cases,actual):
            expected=compute(data,metric,start,end,asof,dimension)
            kind=result_type(metric) if metric is not None else None
            assert compare_rows(rows,expected,kind),(metric,dimension,rows,expected)
            print({'metric':metric,'dimension':dimension,'start':start,'end':end,'actual_spark':rows,'independent_gold':expected,'storage':'hdfs'})
