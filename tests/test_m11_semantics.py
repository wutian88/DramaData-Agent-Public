import pytest,sqlglot,duckdb
from eval.gold.compute import compute
from metrics.sql import metric_sql
from warehouse.clean import SCHEMAS
from agent.guard import validate_sql
from agent.auth import Principal
@pytest.mark.parametrize('dimension',[None,'dt','channel'])
def test_active_payer_intersection_and_unlock_activity(dimension):
    data={n:[] for n in SCHEMAS}
    data['dwd_users']=[dict(user_id=u,install_date='2026-01-01',install_channel_id='c',install_campaign_id='p',region='r') for u in ['active','inactive']]
    data['dwd_activity']=[dict(event_id='unlock',user_id='active',dt='2026-01-01',drama_id='d',event_type='unlock',ingest_time='2026-01-01T00:00:00')]
    data['dwd_orders']=[dict(order_id=u,user_id=u,amount_cents=100,status='paid',pay_time='2026-01-01T00:00:00',dt='2026-01-01') for u in ['active','inactive']]
    con=duckdb.connect()
    for n,schema in SCHEMAS.items():
        con.execute(f"CREATE TABLE {n} ("+', '.join(f'{k} {v}' for k,v in schema.items())+')')
        if data[n]:con.executemany(f'INSERT INTO {n} VALUES ('+','.join('?' for _ in schema)+')',[tuple(r[k] for k in schema) for r in data[n]])
    for metric,value in [('dau',1),('pay_rate',1.0)]:
        sql=validate_sql(metric_sql(metric,'2026-01-01','2026-01-01',dimension,'2026-01-14'),Principal('a','admin'))
        rows=con.execute(sqlglot.transpile(sql,read='spark',write='duckdb')[0]).fetchall()
        assert len(rows)==1 and rows[0][-1]==value
        assert compute(data,metric,'2026-01-01','2026-01-01','2026-01-14',dimension)[0]['value']==value
    con.close()

def test_cross_day_hand_calculation(add_intersection_fixture,tmp_path):
    from simulator.generate import generate_raw
    from warehouse.engine import Warehouse
    from warehouse.clean import clean
    raw=generate_raw(profile='smoke')
    for table in raw:raw[table]=[]
    add_intersection_fixture(raw)
    w=Warehouse(tmp_path);w.build(raw=raw)
    data,_=clean(raw)
    for dimension,expected in [(None,[{'value':2/3}]),('dt',[{'dimension':'2026-01-01','value':1/3}]),('channel',[{'dimension':'edge','value':2/3}])]:
        sql=validate_sql(metric_sql('pay_rate','2026-01-01','2026-01-02',dimension,'2026-01-14'),Principal('a','admin'))
        actual=w.query(sql)
        assert len(actual)==len(expected)
        assert actual[0]['value']==pytest.approx(expected[0]['value'])
        assert compute(data,'pay_rate','2026-01-01','2026-01-02','2026-01-14',dimension)==expected


@pytest.mark.parametrize('metric',['retention_d1','roas_d7'])
@pytest.mark.parametrize('dimension',[None,'channel','dt'])
def test_fully_immature_cohorts_keep_null_and_group_presence(tmp_path,metric,dimension):
    from warehouse.engine import Warehouse
    from eval.gold.compute import read_dwd
    w=Warehouse(tmp_path);w.build(profile='smoke')
    sql=validate_sql(metric_sql(metric,'2026-01-14','2026-01-14',dimension,'2026-01-14'),Principal('a','admin'))
    rows=w.query(sql)
    from eval.compare import compare_rows
    assert compare_rows(rows,compute(read_dwd(w),metric,'2026-01-14','2026-01-14','2026-01-14',dimension),'ratio')
    assert all(r['value'] is None for r in rows)
