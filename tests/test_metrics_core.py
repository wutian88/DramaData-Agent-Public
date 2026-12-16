from pathlib import Path
import pytest

def test_catalog_has_exact_m1_metrics_and_executable_schema():
    from metrics.catalog import catalog, validate_catalog
    from metrics.catalog import LEGACY_IDS, P1_CONTRACTS
    assert set(catalog) == LEGACY_IDS | P1_CONTRACTS.keys()
    assert len(LEGACY_IDS)==12 and len(P1_CONTRACTS)==7
    assert validate_catalog() == []
    assert catalog['roas_d7']['observation_window'] == 7

def test_sql_preserves_refunded_payment_and_event_day_refunds():
    from metrics.sql import metric_sql
    sql = metric_sql('gross_pay','2026-01-01','2026-01-08')
    assert "'refunded'" in sql
    assert 'refund_time' not in sql
    assert 'dwd_refunds' in metric_sql('refund_amount','2026-01-01','2026-01-08')

def test_gold_refund_cohort_and_distinct():
    from eval.gold.compute import compute
    data={'dwd_users':[dict(user_id='u', install_date='2026-01-01',install_channel_id='c',install_campaign_id='p',region='r')], 'dwd_activity':[dict(user_id='u',dt='2026-01-01'),dict(user_id='u',dt='2026-01-02')], 'dwd_orders':[dict(user_id='u',amount_cents=1000,status='refunded',dt='2026-01-01')], 'dwd_refunds':[dict(user_id='u',amount_cents=200,dt='2026-01-02')], 'dwd_ad_revenue':[], 'dwd_spend':[dict(campaign_id='p',channel_id='c',dt='2026-01-01',spend_cents=1000,installs=1)]}
    assert compute(data,'dau','2026-01-01','2026-01-02','2026-01-08')[0]['value']==1
    assert compute(data,'gross_pay','2026-01-01','2026-01-02','2026-01-08')[0]['value']==10
    assert compute(data,'roas_d7','2026-01-01','2026-01-01','2026-01-08')[0]['value']==.8
    assert compute(data,'roas_d7','2026-01-01','2026-01-01','2026-01-05')[0]['value'] is None
def test_metric_sql_matches_independent_dwd_for_cohort_and_grouped(tmp_path):
    from warehouse.engine import Warehouse
    from metrics.sql import metric_sql
    from eval.gold.compute import compute,read_dwd
    from eval.compare import compare_rows
    w=Warehouse(tmp_path);w.build()
    data=read_dwd(w)
    for metric in ['retention_d1','roas_d7']:
        actual=w.query(metric_sql(metric,'2026-01-01','2026-01-07','install_channel','2026-01-14'))
        expected=compute(data,metric,'2026-01-01','2026-01-07','2026-01-14','install_channel')
        assert compare_rows(actual,expected,kind='ratio'),(metric,actual,expected)
def test_mixed_cohort_rows_keep_mature_day_and_null_only_unmature(tmp_path):
    from warehouse.engine import Warehouse
    from metrics.sql import metric_sql
    w=Warehouse(tmp_path);w.build()
    rows=w.query(metric_sql('roas_d7','2026-01-07','2026-01-10','dt','2026-01-14'))
    keyed={r['dimension']:r['value'] for r in rows}
    assert keyed['2026-01-07'] is not None
    assert keyed['2026-01-10'] is None
def test_catalog_rejects_nonexistent_expression_columns(monkeypatch):
    from metrics.catalog import catalog,validate_catalog
    monkeypatch.setitem(catalog['gross_pay']['numerator'],'expr','SUM(secret_nonexistent_field)')
    assert any('secret_nonexistent_field' in str(e) for e in validate_catalog())
def test_handwritten_maturity_fixture_is_independent_of_generated_expectations(tmp_path):
    import duckdb
    from metrics.sql import metric_sql
    from eval.gold.compute import compute
    import sqlglot
    # Jan1 and Jan8 cohorts each cost 10 yuan. Historical refunded payment is 20 yuan,
    # two partial refunds of 2+3 yuan; day7 payment 99 yuan must be excluded.
    data={'dwd_users':[dict(user_id='a',install_date='2026-01-01',install_channel_id='c',install_campaign_id='p',region='r'),dict(user_id='b',install_date='2026-01-08',install_channel_id='c',install_campaign_id='p',region='r')], 'dwd_activity':[dict(user_id='a',dt='2026-01-02'),dict(user_id='b',dt='2026-01-09')], 'dwd_orders':[dict(user_id='a',amount_cents=2000,status='refunded',dt='2026-01-01'),dict(user_id='a',amount_cents=9900,status='paid',dt='2026-01-08')], 'dwd_refunds':[dict(user_id='a',amount_cents=200,dt='2026-01-02'),dict(user_id='a',amount_cents=300,dt='2026-01-03')], 'dwd_ad_revenue':[], 'dwd_spend':[dict(campaign_id='p',channel_id='c',dt='2026-01-01',spend_cents=1000,installs=1),dict(campaign_id='p',channel_id='c',dt='2026-01-08',spend_cents=1000,installs=1)]}
    from warehouse.clean import SCHEMAS
    con=duckdb.connect()
    for table,schema in SCHEMAS.items():
        con.execute('CREATE TABLE '+table+' ('+', '.join(k+' '+v for k,v in schema.items())+')')
        for row in data[table]:
            con.execute('INSERT INTO '+table+' ('+', '.join(row)+') VALUES ('+','.join('?' for _ in row)+')',list(row.values()))
    sql=metric_sql('roas_d7','2026-01-01','2026-01-08','dt','2026-01-09')
    actual=dict(con.execute(sqlglot.transpile(sql,read='spark',write='duckdb')[0]).fetchall())
    assert actual=={'2026-01-01':1.5,'2026-01-08':None}
    expected=compute(data,'roas_d7','2026-01-01','2026-01-08','2026-01-09','dt')
    assert expected==[{'dimension':'2026-01-01','value':1.5},{'dimension':'2026-01-08','value':None}]
    con.close()
