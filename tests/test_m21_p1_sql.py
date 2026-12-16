from m21_hand_fixture import fixture
import duckdb,sqlglot,pytest
from metrics.p1 import metric_sql
from agent.guard import validate_sql
from agent.auth import Principal
from warehouse.clean import SCHEMAS


@pytest.mark.parametrize('metric,expected',[('play_count',3),('unlock_rate',.5),('arpu',16/3),('arppu',7.5),('ctr',.1),('retention_d7',2/3),('roi_d7',1.)])
def test_p1_sql_against_preexisting_hand_gold(metric,expected):
    data=fixture();con=duckdb.connect()
    for table,columns in SCHEMAS.items():
        con.execute('CREATE TABLE '+table+' ('+','.join(n+' '+t for n,t in columns.items())+')')
        for row in data[table]:con.execute('INSERT INTO '+table+' VALUES ('+','.join('?' for _ in columns)+')',[row.get(n) for n in columns])
    query=metric_sql(metric,'2026-01-01','2026-01-02',None,'2026-01-09')
    safe=validate_sql(query,Principal('p1','admin'))
    assert con.execute(sqlglot.transpile(safe,read='spark',write='duckdb')[0]).fetchone()[0]==pytest.approx(expected)
    con.close()


@pytest.mark.parametrize('metric',['arpu','retention_d7'])
@pytest.mark.parametrize('dimension',[None,'dt','install_channel','install_campaign'])
def test_other_event_types_do_not_count_as_active(metric,dimension):
    from eval.gold.m21 import compute
    data=fixture()
    data['dwd_users'].append(dict(user_id='pause-only',install_date='2026-01-01',install_channel_id='x',install_campaign_id='p'))
    data['dwd_activity'].extend([dict(event_id='pause-now',user_id='pause-only',dt='2026-01-01',event_type='pause'),dict(event_id='pause-later',user_id='b',dt='2026-01-08',event_type='pause')])
    con=duckdb.connect()
    try:
        for table,columns in SCHEMAS.items():
            con.execute('CREATE TABLE '+table+' ('+','.join(n+' '+t for n,t in columns.items())+')')
            for row in data[table]:con.execute('INSERT INTO '+table+' VALUES ('+','.join('?' for _ in columns)+')',[row.get(n) for n in columns])
        safe=validate_sql(metric_sql(metric,'2026-01-01','2026-01-02',dimension,'2026-01-09'),Principal('p1','admin'))
        actual=sorted(con.execute(sqlglot.transpile(safe,read='spark',write='duckdb')[0]).fetchall(),key=lambda r:str(r[0]))
        expected=compute(data,metric,'2026-01-01','2026-01-02','2026-01-09',dimension)
        assert len(actual)==len(expected)
        for got,want in zip(actual,expected):
            assert got[-1]==pytest.approx(want['value'])
    finally:con.close()


@pytest.mark.parametrize('metric,days',[('retention_d7',86),('roi_d7',87)])
def test_p1_cohort_window_limit(metric,days):
    from datetime import date,timedelta
    start=date(2026,1,1)
    end=(start+timedelta(days=days-1)).isoformat()
    validate_sql(metric_sql(metric,start.isoformat(),end,None,'2026-06-01'),Principal('p1','admin'))
    with pytest.raises(ValueError):metric_sql(metric,start.isoformat(),(start+timedelta(days=days)).isoformat(),None,'2026-06-01')


@pytest.mark.parametrize('seed',range(5))
def test_seeded_p1_differential_with_other_events(seed):
    import random
    from eval.gold.m21 import compute
    rng=random.Random(seed);data=fixture()
    for event in data['dwd_activity']:
        event['event_type']=rng.choice(['play','complete','unlock','pause'])
    for table in ['dwd_orders','dwd_refunds','dwd_ad_revenue']:
        for row in data[table]:row['amount_cents']=rng.randrange(0,1001)
    con=duckdb.connect()
    try:
        for table,columns in SCHEMAS.items():
            con.execute('CREATE TABLE '+table+' ('+','.join(n+' '+t for n,t in columns.items())+')')
            for row in data[table]:con.execute('INSERT INTO '+table+' VALUES ('+','.join('?' for _ in columns)+')',[row.get(n) for n in columns])
        for metric in ['play_count','unlock_rate','arpu','ctr','retention_d7']:
            for dimension in [None,'dt','install_channel','install_campaign']:
                query=validate_sql(metric_sql(metric,'2026-01-01','2026-01-02',dimension,'2026-01-09'),Principal('p1','admin'))
                actual=sorted(con.execute(sqlglot.transpile(query,read='spark',write='duckdb')[0]).fetchall(),key=lambda r:str(r[0]))
                expected=compute(data,metric,'2026-01-01','2026-01-02','2026-01-09',dimension)
                assert len(actual)==len(expected),(seed,metric,dimension)
                for got,want in zip(actual,expected):
                    if dimension:assert got[0]==want['dimension']
                    assert got[-1] is None if want['value'] is None else got[-1]==pytest.approx(want['value'])
    finally:con.close()


@pytest.mark.parametrize('dimension',[None,'dt','install_channel','install_campaign'])
@pytest.mark.parametrize('as_of',['2026-01-02','2026-01-08'])
def test_immature_and_mixed_maturity_match_independent_gold(dimension,as_of):
    from eval.gold.m21 import compute
    data=fixture();con=duckdb.connect()
    try:
        for table,columns in SCHEMAS.items():
            con.execute('CREATE TABLE '+table+' ('+','.join(n+' '+t for n,t in columns.items())+')')
            for row in data[table]:con.execute('INSERT INTO '+table+' VALUES ('+','.join('?' for _ in columns)+')',[row.get(n) for n in columns])
        query=validate_sql(metric_sql('retention_d7','2026-01-01','2026-01-02',dimension,as_of),Principal('p1','admin'))
        actual=sorted(con.execute(sqlglot.transpile(query,read='spark',write='duckdb')[0]).fetchall(),key=lambda r:str(r[0]))
        expected=compute(data,'retention_d7','2026-01-01','2026-01-02',as_of,dimension)
        assert len(actual)==len(expected)
        for got,want in zip(actual,expected):
            if dimension:assert got[0]==want['dimension']
            assert got[-1] is None if want['value'] is None else got[-1]==pytest.approx(want['value'])
    finally:con.close()


@pytest.mark.parametrize('metric',['play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7'])
@pytest.mark.parametrize('dimension',['dt','install_channel','install_campaign'])
def test_grouped_p1_guarded_sql_matches_independent_oracle(metric,dimension):
    from eval.gold.m21 import compute
    data=fixture();con=duckdb.connect()
    for table,columns in SCHEMAS.items():
        con.execute('CREATE TABLE '+table+' ('+','.join(n+' '+t for n,t in columns.items())+')')
        for row in data[table]:con.execute('INSERT INTO '+table+' VALUES ('+','.join('?' for _ in columns)+')',[row.get(n) for n in columns])
    safe=validate_sql(metric_sql(metric,'2026-01-01','2026-01-02',dimension,'2026-01-09'),Principal('p1','admin'))
    actual=sorted(con.execute(sqlglot.transpile(safe,read='spark',write='duckdb')[0]).fetchall(),key=lambda r:str(r[0]))
    expected=compute(data,metric,'2026-01-01','2026-01-02','2026-01-09',dimension)
    assert [r[0] for r in actual]==[r['dimension'] for r in expected]
    for got,want in zip(actual,expected):
        if want['value'] is None:assert got[1] is None
        else:assert got[1]==pytest.approx(want['value'])
    con.close()
