import pytest
from agent.guard import validate_sql, GuardError
from agent.auth import Principal
B="dt BETWEEN '2026-01-01' AND '2026-01-07'"
@pytest.mark.parametrize('group',['ALL','ROLLUP(user_id)','CUBE(user_id)','GROUPING SETS ((user_id))','user_id WITH ROLLUP'])
def test_unsupported_group_forms_fail_closed(group):
    with pytest.raises(GuardError,match='Unsupported grouping form'):validate_sql(f"SELECT user_id,SUM(amount_cents) AS n FROM dwd_orders WHERE {B} GROUP BY {group}",Principal('a','admin'))
@pytest.mark.parametrize('projection,suffix',[("SUM(amount_cents) AS order_id","HAVING MIN(order_id) >= ''"),("amount_cents,ROW_NUMBER() OVER (PARTITION BY dt ORDER BY order_id) AS order_id",''),("SUM(amount_cents) AS order_id",'ORDER BY order_id')])
def test_alias_cannot_shadow_restricted_physical_column(projection,suffix):
    with pytest.raises(GuardError,match='shadows'):validate_sql(f'SELECT {projection} FROM dwd_orders WHERE {B} {suffix}',Principal('a','ads'))
def test_legitimate_alias_and_physical_column_remain_valid():
    assert validate_sql(f'SELECT user_id,SUM(amount_cents) AS revenue FROM dwd_orders WHERE {B} GROUP BY user_id ORDER BY revenue',Principal('a','ads'))
def test_demo_auth_is_explicit_opt_in(monkeypatch):
    from agent.auth import authenticate
    monkeypatch.delenv('DRAMA_AUTH_CONFIG',raising=False);monkeypatch.delenv('ALLOW_DEMO_AUTH',raising=False)
    with pytest.raises(ValueError):authenticate('demo-admin')
    monkeypatch.setenv('ALLOW_DEMO_AUTH','1');assert authenticate('demo-admin').role=='admin'

@pytest.mark.parametrize('role',['content','ads','finance','admin','unknown'])
def test_retrieval_filters_before_embedding_for_each_role(role,monkeypatch):
    import agent.retrieval as module
    from metrics.catalog import catalog
    from agent.auth import allowed_metric
    texts=[];original=module.embedding
    def spy(text):texts.append(text);return original(text)
    monkeypatch.setattr(module,'embedding',spy)
    p=Principal('test',role);result=module.retrieve('test query',p,k=100)
    forbidden=[name for name in catalog if not allowed_metric(p,name)]
    assert not set(forbidden)&set(result['indexed_metrics'])
    for text in texts[:-1]:assert not any(text.startswith(name+' ') for name in forbidden)
    assert result['excluded_metric_count']==len(forbidden)
    assert result['indexed_document_count']==len(texts)-1 if texts else result['indexed_document_count']==0

def test_equivalence_detects_same_row_count_changed_content():
    from warehouse.equivalence import fingerprint
    assert fingerprint([{'x':1},{'x':2}],['x'])==fingerprint([{'x':2},{'x':1}],['x'])
    assert fingerprint([{'x':1},{'x':2}],['x'])!=fingerprint([{'x':1},{'x':1}],['x'])

def test_nonadmin_errors_do_not_expose_backend_details():
    from agent.engine import ask
    class Snapshot:
        _test_skip_data_check = True
        def status(self):return {'data_as_of':'2026-01-14'}
        def query(self,*args,**kwargs):raise RuntimeError('hidden_order_id private_path')
    result=ask('付费总额',Principal('f','finance'),Snapshot())
    assert 'hidden_order_id' not in str(result) and 'private_path' not in str(result)

def test_build_rejects_matching_counts_but_different_spark_dwd(tmp_path,monkeypatch):
    import warehouse.spark_backend as backend
    from warehouse.clean import clean
    from simulator.generate import generate_raw
    tables,_=clean(generate_raw(profile='smoke'))
    from warehouse.equivalence import fingerprint
    import copy
    good={n:fingerprint(v,list(__import__('warehouse.clean',fromlist=['SCHEMAS']).SCHEMAS[n])) for n,v in tables.items()}
    response={'dwd_row_counts':{n:len(v) for n,v in tables.items()},'dwd_fingerprints':good,'database':'unused','ads':[],'table_names':list(tables)}
    monkeypatch.setattr(backend,'_request',lambda *a,**k:response)
    assert backend.build_spark(tmp_path,{},tables,'v'+'0'*32,'2026-01-14')[0]=='unused'
    from warehouse.clean import SCHEMAS
    changed=copy.deepcopy(tables['dwd_orders']);changed[0]['amount_cents']+=1
    response['dwd_fingerprints']={**good,'dwd_orders':fingerprint(changed,list(SCHEMAS['dwd_orders']))}
    with pytest.raises(ValueError,match='row multiset'):backend.build_spark(tmp_path,{},tables,'v'+'0'*32,'2026-01-14')
    changed=copy.deepcopy(tables['dwd_orders']);changed[-1]=copy.deepcopy(changed[0])
    response['dwd_fingerprints']={**good,'dwd_orders':fingerprint(changed,list(SCHEMAS['dwd_orders']))}
    with pytest.raises(ValueError,match='row multiset'):backend.build_spark(tmp_path,{},tables,'v'+'0'*32,'2026-01-14')

def test_nonphysical_alias_inside_function_is_not_alias_reference():
    with pytest.raises(GuardError,match='Unknown or ambiguous'):
        validate_sql(f'SELECT SUM(amount_cents) AS revenue FROM dwd_orders WHERE {B} HAVING MIN(revenue)>1',Principal('a','admin'))
    assert validate_sql(f'SELECT SUM(amount_cents) AS revenue FROM dwd_orders WHERE {B} ORDER BY revenue',Principal('a','admin'))

@pytest.mark.parametrize('metric,end',[('roas_d7','2026-03-29'),('retention_d1','2026-04-03')])
def test_planner_rejects_windows_exceeding_scan_horizon(metric,end):
    from agent.planner import parse_question
    with pytest.raises(ValueError,match='scan horizon'):parse_question(f'2026-01-01 到 {end} {metric}','2026-12-31')

def test_cleaning_exact_hand_fixture(add_intersection_fixture):
    import copy
    from simulator.generate import generate_raw
    from warehouse.clean import clean
    raw=generate_raw(profile='smoke')
    for key in raw:raw[key]=[]
    add_intersection_fixture(raw)
    raw['fact_order'].append(copy.deepcopy(raw['fact_order'][0]))
    raw['fact_order'].append(dict(raw['fact_order'][0],order_id='negative',amount_cents=-1))
    raw['fact_order'].append(dict(raw['fact_order'][0],order_id=None))
    raw['fact_play_event'].append(dict(raw['fact_play_event'][0],event_id='orphan',user_id='missing'))
    raw['fact_play_event'].append(dict(raw['fact_play_event'][0],event_id='bad-date',dt='not-date'))
    rows,report=clean(raw)
    assert report['rules']=={'deduplicated':1,'invalid_record':3,'null_key':1}
    assert {x['order_id'] for x in rows['dwd_orders']}=={'edge-A','edge-B','edge-C','edge-D'}
    assert {x['event_id'] for x in rows['dwd_activity']}=={'edge-A','edge-B','edge-D'}

@pytest.mark.parametrize('error',[RuntimeError,ValueError,TimeoutError,GuardError,lambda m:__import__('warehouse.spark_backend',fromlist=['SparkQueryError']).SparkQueryError({'error':m})])
def test_error_markers_absent_from_http_and_stored_trace(tmp_path,monkeypatch,error):
    import json,sqlite3
    import agent.api as module
    from fastapi.testclient import TestClient
    from warehouse.engine import Warehouse
    from agent.engine import ask
    marker='private_column_and_path_marker'
    calls=[]
    class FailedSnapshot:
        _test_skip_data_check = True
        def status(self):return {'data_as_of':'2026-01-14'}
        def query(self,*a,**k):
            calls.append(True)
            raise error(marker)
    result=ask('付费总额',Principal('f','finance'),FailedSnapshot())
    assert result['behavior']=='refuse' and calls
    assert marker not in json.dumps(result)
    Warehouse(tmp_path).build(profile='smoke')
    original=module.ask
    monkeypatch.setattr(module,'ask',lambda *a,**k:original(a[0],a[1],FailedSnapshot()))
    with TestClient(module.create_app(root=tmp_path,storage='local')) as client:
        response=client.post('/ask',headers={'Authorization':'Bearer demo-finance'},json={'question':'付费总额'})
        assert response.status_code==200 and marker not in response.text
    with sqlite3.connect(tmp_path/'service.sqlite') as con:
        assert marker not in str(con.execute('SELECT payload FROM traces').fetchall())

@pytest.mark.parametrize('metric,days',[('roas_d7',87),('retention_d1',92)])
def test_planner_accepts_maximum_scan_horizon(metric,days):
    from datetime import date,timedelta
    from agent.planner import parse_question
    end=(date(2026,1,1)+timedelta(days=days-1)).isoformat()
    plan=parse_question(f'2026-01-01 到 {end} {metric}','2026-12-31')
    assert plan['start']=='2026-01-01' and plan['end']==end


def test_uncaught_api_error_is_sanitized_and_recorded(tmp_path,monkeypatch):
    import json,sqlite3
    import agent.api as module
    from warehouse.engine import Warehouse
    from fastapi.testclient import TestClient
    Warehouse(tmp_path).build(profile='smoke')
    calls=[]
    def fail(*args,**kwargs):
        calls.append(True)
        raise RuntimeError('private_api_marker')
    monkeypatch.setattr(module,'ask',fail)
    with TestClient(module.create_app(root=tmp_path,storage='local')) as client:
        response=client.post('/ask',headers={'Authorization':'Bearer demo-finance'},json={'question':'付费总额'})
        assert response.status_code==503 and calls
        assert 'private_api_marker' not in response.text
    with sqlite3.connect(tmp_path/'service.sqlite') as con:
        traces=con.execute('SELECT payload FROM traces').fetchall()
        assert traces and 'private_api_marker' not in str(traces)
        assert json.loads(traces[0][0])=={'error':'RuntimeError'}


def test_failed_native_equivalence_has_audit_record_without_publication(tmp_path,monkeypatch):
    import sqlite3
    from warehouse.engine import Warehouse
    import warehouse.spark_backend as backend
    def fail(*args,**kwargs):raise ValueError('quality: Spark/Python DWD row multiset differs')
    monkeypatch.setattr(backend,'build_spark',fail)
    w=Warehouse(tmp_path,storage='hdfs')
    with pytest.raises(ValueError,match='row multiset'):w.build(profile='smoke',batch_id='bad-equivalence')
    assert w.current_batch() is None
    with sqlite3.connect(tmp_path/'registry.sqlite') as con:
        assert con.execute('SELECT status FROM snapshots').fetchall()==[('failed',)]
        assert con.execute('SELECT rule,passed FROM quality_results').fetchall()==[('spark_python_dwd_multiset_equivalence',0)]
        assert con.execute('SELECT COUNT(*) FROM active_snapshot').fetchone()[0]==0


def test_native_schema_quality_error_is_reclassified_for_build_audit(tmp_path,monkeypatch):
    import warehouse.spark_backend as backend
    def fail(*args,**kwargs):raise backend.SparkQueryError({'error':'quality: unexpected Spark DWD columns: dwd_orders','exception_type':'ValueError','exception_module':'builtins'})
    monkeypatch.setattr(backend,'_request',fail)
    with pytest.raises(ValueError,match='unexpected Spark DWD columns'):backend.build_spark(tmp_path,{}, {},'v'+'0'*32,'2026-01-14')


def test_registry_connections_commit_rollback_and_close(tmp_path):
    import sqlite3
    from warehouse.engine import Warehouse
    w=Warehouse(tmp_path)
    with w._connect_registry() as con:
        con.execute('CREATE TABLE handle_probe (n INTEGER)')
        con.execute('INSERT INTO handle_probe VALUES (1)')
    with pytest.raises(sqlite3.ProgrammingError):con.execute('SELECT 1')
    with pytest.raises(RuntimeError):
        with w._connect_registry() as tx:
            tx.execute('INSERT INTO handle_probe VALUES (2)')
            raise RuntimeError('rollback')
    with w._connect_registry() as check:
        assert [row[0] for row in check.execute('SELECT n FROM handle_probe')]==[1]
