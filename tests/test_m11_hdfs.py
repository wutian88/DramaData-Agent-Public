"""Native dirty input, idempotence, late full-snapshot backfill, real quality failure."""
import copy,os,sqlite3
from pathlib import Path
import pytest
from warehouse.engine import Warehouse
from warehouse.clean import clean,SCHEMAS
from warehouse.equivalence import fingerprint
from warehouse.spark_backend import _hdfs
from simulator.generate import generate_raw
pytestmark=pytest.mark.skipif(os.getenv('RUN_HDFS_INTEGRATION')!='1',reason='Explicit native M1.1 gate')
def test_native_dirty_idempotence_late_backfill_and_real_quality_failure(tmp_path,add_intersection_fixture):
    w=Warehouse(tmp_path,storage='hdfs')
    raw=add_intersection_fixture(generate_raw(profile='smoke',dirty_ratio=.05,late_ratio=.2))
    template=next(o for o in raw['fact_order'] if o['status']=='paid' and o['amount_cents']>0)
    amounts=[None,'',7,'7',7.0,7.5,-1,'1e2',True,'abc','1_000','7\n','7\u2028','9223372036854775808']
    for i,value in enumerate(amounts):raw['fact_order'].append(dict(template,order_id=f'typed-{i}',amount_cents=value))
    dates=['2026-01-01','2026-1-1','20260101','2026-01-01T00:00:00','2026-02-30','0000-01-01','2026-01-01\n']
    for i,value in enumerate(dates):
        raw['dim_user'].append(dict(raw['dim_user'][0],user_id=f'date-user-{i}',install_date=value))
        raw['fact_play_event'].append(dict(raw['fact_play_event'][0],event_id=f'date-event-{i}',dt=value))
    raw['dim_user'].append(dict(raw['dim_user'][0],user_id='immature-only',install_date='2026-01-14',install_channel_id='immature'))
    report=w.build(raw=raw,batch_id='m11-dirty-A')
    expected,cleaning=clean(raw)
    assert cleaning['rules']['deduplicated']>0 and cleaning['rules']['invalid_record']>0
    assert any(x['rule']=='spark_python_dwd_multiset_equivalence' and x['passed'] for x in report['quality']['checks'])
    names=list(SCHEMAS)
    business_sql='SELECT user_id,dt,active,play_events,gross_pay_cents,refund_cents,ad_revenue_cents FROM dws_user_daily ORDER BY user_id,dt'
    first=w.query_many(['SELECT * FROM '+n for n in names]+[business_sql],timeout=60,max_rows=10000)
    actual=dict(zip(names,first));business_before=first[-1]
    assert {o['order_id'] for o in actual['dwd_orders'] if o['order_id'].startswith('typed-')}=={'typed-2','typed-3','typed-4'}
    assert {u['user_id'] for u in actual['dwd_users'] if u['user_id'].startswith('date-user-')}=={'date-user-0'}
    assert {e['event_id'] for e in actual['dwd_activity'] if e['event_id'].startswith('date-event-')}=={'date-event-0'}
    hashes={n:fingerprint(actual[n],list(SCHEMAS[n])) for n in names}
    assert hashes=={n:fingerprint(expected[n],list(SCHEMAS[n])) for n in names}
    assert len(business_before)==len({(r['user_id'],r['dt']) for r in business_before})
    from metrics.sql import metric_sql
    from agent.guard import validate_sql
    from agent.auth import Principal
    from eval.gold.compute import compute
    maturity_sqls=[validate_sql(metric_sql('retention_d1','2026-01-14','2026-01-14',d,'2026-01-14'),Principal('maturity','admin')) for d in [None,'channel','dt']]
    maturity=w.query_many(maturity_sqls,timeout=60,max_rows=100,max_bytes=1000000,guarded=True)
    assert maturity==[[{'value':None}],[{'dimension':'immature','value':None}],[{'dimension':'2026-01-14','value':None}]]
    print({'immature_retention_nonempty_groups':maturity})
    # Unique edge channel isolates the four-user hand calculation from smoke.
    sqls=[validate_sql(metric_sql('pay_rate','2026-01-01','2026-01-02',d,'2026-01-14'),Principal('edge','admin')) for d in ['channel','dt']]
    # User-window aggregate on this fixture is checked via explicit safe channel filter.
    channel_rows=w.query(sqls[0],timeout=60,guarded=True)
    assert next(x['value'] for x in channel_rows if x['dimension']=='edge')==pytest.approx(2/3)
    edge={n:[x for x in rows if x.get('user_id','').startswith('edge-')] for n,rows in expected.items()}
    assert compute(edge,'pay_rate','2026-01-01','2026-01-02','2026-01-14')[0]['value']==pytest.approx(2/3)
    edge_sql=metric_sql('pay_rate','2026-01-01','2026-01-02','dt','2026-01-14').replace("FROM dwd_activity WHERE", "FROM dwd_activity WHERE user_id IN ('edge-A','edge-B','edge-C','edge-D') AND").replace("FROM dwd_orders WHERE", "FROM dwd_orders WHERE user_id IN ('edge-A','edge-B','edge-C','edge-D') AND")
    daily=w.query(validate_sql(edge_sql,Principal('edge','admin')),timeout=60,guarded=True)
    assert daily==[{'dimension':'2026-01-01','value':pytest.approx(1/3)}]
    print({'hand_fixture_window':2/3,'hand_fixture_daily':daily,'inactive_payer_excluded':True})
    first_version=w.status()['version']
    w.build(raw=raw,batch_id='m11-identical-B')
    assert w.status()['version']!=first_version
    repeated=w.query_many(['SELECT * FROM '+n for n in names]+[business_sql],timeout=60,max_rows=10000)
    assert repeated[-1]==business_before
    again=dict(zip(names,repeated))
    assert hashes=={n:fingerprint(again[n],list(SCHEMAS[n])) for n in names}
    # Full snapshots intentionally handle late rows inside and outside lookback_days.
    for dt in ['2026-01-13','2026-01-01']:
        event=dict(raw['fact_play_event'][0],event_id='m11-late-'+dt,dt=dt,ingest_time='2026-01-16T01:00:00')
        raw['fact_play_event'].append(event)
    w.build(raw=raw,batch_id='m11-late-C')
    rows,business_late=w.query_many(["SELECT event_id FROM dwd_activity WHERE event_id IN ('m11-late-2026-01-13','m11-late-2026-01-01')",business_sql],timeout=60)
    assert {x['event_id'] for x in rows}=={'m11-late-2026-01-13','m11-late-2026-01-01'}
    # Verify a business output, not only persistence of the two late event IDs.
    from collections import Counter
    expected_late,_=clean(raw)
    events=Counter((r['user_id'],r['dt']) for r in expected_late['dwd_activity'])
    assert len(business_late)==len({(r['user_id'],r['dt']) for r in business_late})
    assert {(r['user_id'],r['dt']):r['play_events'] for r in business_late if r['active']}==dict(events)
    before_events=Counter();after_events=Counter()
    for r in business_before:before_events[r['dt']]+=r['play_events']
    for r in business_late:after_events[r['dt']]+=r['play_events']
    assert after_events-before_events==Counter({'2026-01-01':1,'2026-01-13':1})
    before=w.status();gross=w.query('SELECT SUM(amount_cents) AS n FROM dwd_orders',timeout=60)
    bad=copy.deepcopy(raw);order=next(o for o in bad['fact_order'] if o['status']=='paid' and o['amount_cents']>0)
    bad['fact_refund'].append({'refund_id':'m11-over-refund','order_id':order['order_id'],'amount_cents':order['amount_cents']+1,'refund_time':order['pay_time'],'dt':order['dt']})
    with pytest.raises(ValueError,match='refund_not_above_payment'):w.build(raw=bad,batch_id='m11-real-bad',fail_quality=False)
    assert w.status()==before and w.query('SELECT SUM(amount_cents) AS n FROM dwd_orders',timeout=60)==gross
    with sqlite3.connect(tmp_path/'registry.sqlite') as con:
        version,status=con.execute("SELECT version,status FROM snapshots WHERE batch_id='m11-real-bad'").fetchone()
        assert status=='failed'
        assert con.execute('SELECT COUNT(*) FROM publish_registry WHERE version=? AND (status!=? OR published_at IS NOT NULL)',(version,'failed')).fetchone()[0]==0
    denied=_hdfs(['-ls',f'/warehouse/snapshots/{version}'],user='reader',check=False)
    assert denied.returncode!=0 and 'Permission denied' in denied.stderr
    denied_cat=_hdfs(['-cat',f'/warehouse/snapshots/{version}/dwd_users/*'],user='reader',check=False)
    assert denied_cat.returncode!=0 and 'Permission denied' in denied_cat.stderr
    print({'native_dirty_equivalence':hashes,'cleaning':cleaning,'idempotence':True,'inside_and_outside_late_backfill':True,'real_quality_failure':'refund_not_above_payment','failed_candidate_reader_denied':True})
