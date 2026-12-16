import copy,json
from pathlib import Path
import pytest,yaml
from jsonschema import validate,ValidationError
from metrics.catalog import catalog,strategy_errors
P1={'play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7'}

def test_public_contract_and_legacy_metadata():
 assert len(catalog)==19 and P1<=catalog.keys()
 from metrics.catalog import query_constraints,result_type,LEGACY_CONSTRAINTS_VERSION
 assert LEGACY_CONSTRAINTS_VERSION=='r12-v1'
 for n,m in catalog.items():
  assert result_type(n) in ('count','money','ratio')
  q=query_constraints(n);assert q['max_scan_days']==93
  assert q['max_query_days']+q['maturity_lag_days']<=93
  assert m['dimension_semantics'].keys()=={'dt','install_channel','install_campaign'}
 assert query_constraints('retention_d7')['max_query_days']==86
 assert query_constraints('roi_d7')['max_query_days']==87
 with pytest.raises(ValueError):result_type('unknown')

@pytest.mark.parametrize('mutation',['missing','unknown','day','offset','dimension','constraint_extra','lag','cycle','expr','legacy_type'])
def test_schema_and_semantic_reject_drift(mutation):
 assert P1<=catalog.keys()
 items=copy.deepcopy(list(catalog.values()));mapping={m['name']:m for m in items}
 if mutation=='missing':del mapping['ctr']['query_constraints']
 elif mutation=='unknown':mapping['arpu']['strategy']['kind']='arbitrary'
 elif mutation=='day':mapping['retention_d7']['strategy']['day']=2
 elif mutation=='offset':mapping['roi_d7']['strategy']['offset']=0
 elif mutation=='dimension':mapping['ctr']['dimensions_allowed'].append('user_id')
 elif mutation=='constraint_extra':mapping['ctr']['query_constraints']['override']=True
 elif mutation=='lag':mapping['retention_d7']['query_constraints']['maturity_lag_days']=0
 elif mutation=='cycle':mapping['roi_d7']['strategy']['base_metric']='roi_d7'
 elif mutation=='legacy_type':mapping['gross_pay']['result_type']='ratio'
 elif mutation=='expr':mapping['play_count']['numerator']['expr']='COUNT(DISTINCT user_id)'
 schema=json.loads((Path(__file__).parents[1]/'metrics/schema.json').read_text())
 try:validate(items,schema)
 except ValidationError:return
 assert strategy_errors(mapping),mutation

def test_original_r12_schema_compatible_and_constraints_identical():
 from metrics.catalog import query_constraints
 import hashlib
 fixture=Path(__file__).parent/'fixtures/r12_metrics.yaml'
 assert hashlib.sha256(fixture.read_bytes()).hexdigest()=='b782eae762ef592cce80d6e80662074717299ae3f3ce817ec5bf3f73497a5380'
 old=yaml.safe_load(fixture.read_text(encoding='utf-8'))
 schema=json.loads((Path(__file__).parents[1]/'metrics/schema.json').read_text());validate(old,schema)
 for m in old:
  n=m['name'];assert query_constraints(n)['max_query_days']==(87 if n=='roas_d7' else 92 if n=='retention_d1' else 93)
  current=copy.deepcopy(catalog[n])
  for k in ('result_type','query_constraints','dimension_semantics'):current.pop(k)
  assert current==m

@pytest.mark.parametrize('mutation',['arppu_denominator','arppu_filters','roi_parent_strategy','roi_parent_window','roi_parent_dimensions'])
def test_p1_references_cannot_silently_change_meaning(mutation):
 mapping=copy.deepcopy(catalog)
 if mutation=='arppu_denominator':
  mapping['pay_users']['numerator']['expr']='COUNT(user_id)'
  mapping['pay_rate']['numerator']['expr']='COUNT(user_id)'
 elif mutation=='arppu_filters':
  mapping['pay_users']['filters']=[]
  mapping['pay_rate']['filters']=[]
 elif mutation=='roi_parent_strategy':mapping['roas_d7']['strategy']={'kind':'aggregate','date_column':'dt'}
 elif mutation=='roi_parent_window':
  mapping['roas_d7']['observation_window']=2
  mapping['roas_d7']['strategy']={'kind':'aggregate','date_column':'dt'}
 else:mapping['roas_d7']['dimensions_allowed']=['dt']
 assert strategy_errors(mapping),mutation
