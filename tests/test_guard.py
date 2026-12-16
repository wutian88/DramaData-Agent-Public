import pytest
from agent.auth import Principal, authenticate, allowed_metric, visible_tables
from agent.guard import validate_sql, GuardError

ADMIN=Principal('a','admin')
CONTENT=Principal('c','content')
BOUND="dt BETWEEN '2026-01-01' AND '2026-01-07'"

def test_auth_credentials():
    assert authenticate('demo-content') == Principal('demo-content','content')
    with pytest.raises(ValueError): authenticate('admin')
    assert not allowed_metric(CONTENT,'gross_pay')
    assert allowed_metric(ADMIN,'gross_pay')
    assert 'dwd_orders' not in visible_tables(CONTENT)
    assert not allowed_metric(Principal('x','unknown'),'dau')

def test_valid_bounded_aggregate_and_limit():
    result=validate_sql(f'SELECT COUNT(DISTINCT user_id) AS n FROM dwd_activity WHERE {BOUND}', CONTENT,max_rows=17)
    assert 'LIMIT 17' in result
    assert 'LIMIT 17' in validate_sql(f'SELECT user_id FROM dwd_activity WHERE {BOUND} LIMIT 999999999',CONTENT,max_rows=17)

def test_valid_aggregate_cte_join():
    sql=f'''WITH a AS (SELECT user_id, SUM(amount_cents) AS amt FROM dwd_orders WHERE {BOUND} GROUP BY user_id),
    b AS (SELECT user_id, SUM(amount_cents) AS ref FROM dwd_refunds WHERE {BOUND} GROUP BY user_id)
    SELECT a.user_id,a.amt,b.ref FROM a LEFT JOIN b ON a.user_id=b.user_id'''
    assert validate_sql(sql,ADMIN)

@pytest.mark.parametrize('sql',[
 'DELETE FROM dwd_orders', 'SELECT 1; SELECT 2', 'SELECT 1 --hidden',
 "SELECT * FROM parquet.`/tmp/data`", 'SELECT * FROM read_parquet(\'/tmp/x\')',
 'SELECT secret FROM dwd_users', 'SELECT * FROM dwd_orders',
 'SELECT user_id FROM dwd_activity',
 "SELECT user_id FROM dwd_activity WHERE dt >= '2026-01-01'",
 f'SELECT user_id FROM dwd_activity WHERE {BOUND} OR 1=1',
 "SELECT user_id FROM dwd_activity WHERE dt BETWEEN '2025-01-01' AND '2026-01-01'",
 "SELECT user_id FROM dwd_activity WHERE dt BETWEEN '2026-01-01' AND '2026-01-07 23:59:59'",
 f'SELECT reflect(user_id) FROM dwd_activity WHERE {BOUND}',
 f'SELECT user_id FROM dwd_activity WHERE {BOUND} UNION SELECT user_id FROM dwd_activity WHERE {BOUND}',
 f'SELECT a.user_id FROM dwd_activity a JOIN dwd_users u WHERE a.{BOUND}',
 f'SELECT a.user_id FROM dwd_activity a CROSS JOIN dwd_users u WHERE a.{BOUND}',
 f'SELECT a.user_id FROM dwd_activity a JOIN dwd_orders b ON a.user_id=b.user_id WHERE a.{BOUND} AND b.{BOUND}',
 f'WITH x AS (SELECT user_id FROM dwd_orders WHERE {BOUND}) SELECT user_id FROM x',
 f'SELECT user_id FROM dwd_activity WHERE {BOUND} AND user_id IN (SELECT user_id FROM dwd_orders)',
 f'SELECT user_id FROM dwd_activity WHERE {BOUND} ORDER BY nonexistent',
])
def test_deny_attacks(sql):
    with pytest.raises(GuardError): validate_sql(sql,CONTENT)

@pytest.mark.parametrize('sql',[
 f'SELECT a.user_id FROM dwd_activity a JOIN dwd_orders b ON a.user_id=b.user_id WHERE a.{BOUND} AND b.{BOUND}',
 f'WITH a AS (SELECT user_id FROM dwd_orders WHERE {BOUND}), b AS (SELECT user_id FROM dwd_refunds WHERE {BOUND}) SELECT a.user_id FROM a JOIN b ON a.user_id=b.user_id',
 f'WITH a AS (SELECT user_id,SUM(amount_cents) amt FROM dwd_orders WHERE {BOUND} GROUP BY user_id), b AS (SELECT user_id,SUM(amount_cents) amt FROM dwd_refunds WHERE {BOUND} GROUP BY user_id) SELECT a.user_id FROM a JOIN b ON a.amt=b.amt',
])
def test_admin_fanout_denied(sql):
    with pytest.raises(GuardError): validate_sql(sql,ADMIN)

@pytest.mark.parametrize('sql',[
 f"WITH a AS (SELECT user_id,SUM(amount_cents) amt FROM dwd_orders WHERE {BOUND} GROUP BY user_id), b AS (SELECT user_id,SUM(amount_cents) amt FROM dwd_refunds WHERE {BOUND} GROUP BY user_id) SELECT a.user_id FROM a JOIN b ON a.user_id=b.user_id OR 1=1",
 f"SELECT a.user_id FROM dwd_orders a JOIN dwd_refunds b ON a.user_id=b.user_id WHERE a.{BOUND}",
 f"SELECT user_id FROM dwd_orders WHERE {BOUND} AND user_id IN (SELECT user_id FROM dwd_users)",
 f"WITH x AS (SELECT user_id FROM dwd_orders WHERE {BOUND}) SELECT (SELECT user_id FROM x) AS y",
 f"SELECT user_id FROM dwd_orders WHERE {BOUND} LIMIT -1",
 f"SELECT user_id FROM dwd_orders WHERE {BOUND} OFFSET 1",
 f"WITH x AS (SELECT user_id FROM dwd_orders WHERE {BOUND}) SELECT z.user_id FROM x z JOIN dwd_users u ON 1=1",
])
def test_admin_scope_bypasses_denied(sql):
    with pytest.raises(GuardError): validate_sql(sql,ADMIN)

def test_ads_column_permission_every_clause():
    ads=Principal('ad','ads')
    for suffix in ['ORDER BY order_id', 'GROUP BY order_id', 'HAVING MIN(order_id)>0']:
        with pytest.raises(GuardError): validate_sql(f'SELECT SUM(amount_cents) AS x FROM dwd_orders WHERE {BOUND} '+suffix,ads)
    with pytest.raises(GuardError): validate_sql(f'SELECT SUM(amount_cents) AS x FROM dwd_orders WHERE {BOUND} AND order_id>0',ads)
    assert validate_sql(f'SELECT SUM(amount_cents) AS x FROM dwd_orders WHERE {BOUND}',ads)

def test_nested_cte_and_qualified_columns():
    sql=f'''WITH x AS (WITH y AS (SELECT a.user_id FROM dwd_activity a WHERE a.{BOUND}) SELECT user_id FROM y)
    SELECT x.user_id,u.region FROM x JOIN dwd_users u ON x.user_id=u.user_id'''
    assert validate_sql(sql,CONTENT)
    with pytest.raises(GuardError): validate_sql(sql.replace('a.user_id','a.order_id'),CONTENT)

def test_scalar_aggregate_join():
    sql=f'''WITH a AS (SELECT SUM(amount_cents) AS amt FROM dwd_orders WHERE {BOUND}),
    b AS (SELECT SUM(amount_cents) AS amt FROM dwd_refunds WHERE {BOUND}) SELECT a.amt-b.amt AS net FROM a JOIN b ON 1=1'''
    assert validate_sql(sql,ADMIN)

def test_valid_dimension_join():
    assert validate_sql(f'SELECT u.region, COUNT(DISTINCT a.user_id) AS n FROM dwd_activity a JOIN dwd_users u ON a.user_id=u.user_id WHERE a.{BOUND} GROUP BY u.region ORDER BY n',CONTENT)

@pytest.mark.parametrize('metric',['dau','new_users','retention_d1','pay_users','pay_rate','gross_pay','refund_amount','net_pay_revenue','ad_revenue','ad_spend','cpa','roas_d7'])
@pytest.mark.parametrize('dimension',[None,'channel','dt'])
def test_metric_templates_authorized(metric,dimension):
    from metrics.sql import metric_sql
    sql=metric_sql(metric,'2026-01-01','2026-01-07',dimension,'2026-02-01')
    assert validate_sql(sql,ADMIN)

@pytest.mark.parametrize('sql',[
 f'WITH u AS (SELECT user_id FROM dwd_users) SELECT a.user_id FROM dwd_activity a JOIN u ON 1=1 WHERE a.{BOUND}',
 f'SELECT a.user_id FROM dwd_activity a JOIN dwd_users u ON a.user_id=u.user_id AND 1=1 JOIN (SELECT region FROM dwd_users) z ON z.region=u.region WHERE a.{BOUND}',
 f'SELECT user_id FROM dwd_activity TABLESAMPLE (1 ROWS) WHERE {BOUND}',
])
def test_derived_dimension_and_table_modifier_attacks(sql):
    with pytest.raises(GuardError): validate_sql(sql,ADMIN)

def test_derived_dimension_unique_join_valid():
    assert validate_sql(f'WITH u AS (SELECT user_id,region FROM dwd_users) SELECT a.user_id,u.region FROM dwd_activity a JOIN u ON a.user_id=u.user_id WHERE a.{BOUND}',ADMIN)

def test_alias_column_renaming_cannot_relabel_restricted_fields():
    sql=f'SELECT o.user_id FROM dwd_orders AS o(user_id,hidden,dt,status,pay_time,other) WHERE o.{BOUND}'
    with pytest.raises(GuardError): validate_sql(sql,Principal('ad','ads'))

@pytest.mark.parametrize('sql',[
 "SELECT user_id FROM dwd_users WHERE EXISTS (SELECT 1 FROM secret_finance)",
 "SELECT user_id FROM dwd_users WHERE EXISTS (SELECT 1 FROM otherdb.dwd_orders)",
 "WITH RECURSIVE x AS (SELECT user_id FROM x) SELECT user_id FROM x",
 f'SELECT db.a.user_id FROM dwd_activity a WHERE a.{BOUND}',
 f'SELECT a.user_id FROM dwd_activity a JOIN dwd_users u ON a.user_id=u.user_id JOIN dwd_users z ON a.user_id=u.user_id WHERE a.{BOUND}',
 'SELECT '+('1+'*2000)+'1 AS value',
 "SELECT '"+('x'*5000)+"' AS value",
])
def test_hidden_select_join_connectivity_and_expression_resource_attacks(sql):
    with pytest.raises(GuardError): validate_sql(sql,ADMIN)

def test_narrow_row_number_supported():
    assert validate_sql(f'SELECT user_id,ROW_NUMBER() OVER (PARTITION BY dt ORDER BY user_id) AS rn FROM dwd_activity WHERE {BOUND}',CONTENT)

@pytest.mark.parametrize('window',[
 'ROW_NUMBER() OVER ()',
 'SUM(amount_cents) OVER (ORDER BY dt ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)',
 'ROW_NUMBER() OVER (ORDER BY user_id)',
 'ROW_NUMBER() OVER (PARTITION BY dt ORDER BY user_id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)',
 'ROW_NUMBER() OVER (PARTITION BY dt ORDER BY amount_cents+1)',
])
def test_windows_fail_closed_except_partitioned_simple_row_number(window):
    with pytest.raises(GuardError): validate_sql(f'SELECT {window} AS rn FROM dwd_orders WHERE {BOUND}',ADMIN)

def test_window_does_not_erase_raw_fact_lineage_or_column_permissions():
    sql=f'''WITH a AS (SELECT user_id, ROW_NUMBER() OVER(PARTITION BY dt ORDER BY user_id) AS rn FROM dwd_orders WHERE {BOUND}),
    b AS (SELECT user_id, SUM(amount_cents) AS amount FROM dwd_refunds WHERE {BOUND} GROUP BY user_id)
    SELECT a.user_id FROM a JOIN b ON a.user_id=b.user_id'''
    with pytest.raises(GuardError):validate_sql(sql,ADMIN)
    with pytest.raises(GuardError):validate_sql(f'SELECT ROW_NUMBER() OVER(PARTITION BY dt ORDER BY order_id) AS rn FROM dwd_orders WHERE {BOUND}',Principal('ad','ads'))

def test_tokenization_errors_are_uniform_guard_denials():
    with pytest.raises(GuardError):validate_sql("SELECT 'unterminated",ADMIN)
