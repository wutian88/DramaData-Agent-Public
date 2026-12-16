import pytest
from agent.auth import Principal,allowed_metric
from metrics.catalog import catalog
from agent.retrieval import retrieve
from agent.engine import ask
from warehouse.engine import Warehouse
P1=['play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7']
@pytest.fixture(scope='module')
def warehouse(tmp_path_factory):
 w=Warehouse(tmp_path_factory.mktemp('p1public'),storage='local');w.build();return w
@pytest.mark.parametrize('role',['admin','finance','content','ads'])
@pytest.mark.parametrize('metric',P1)
def test_role_matrix_direct_alias_retrieval_and_ask(warehouse,role,metric):
 p=Principal('p1-'+role,role);allowed=role in ('admin','finance')
 assert allowed_metric(p,metric)==allowed
 for label in (metric,catalog[metric]['display_name'],catalog[metric]['synonyms'][0]):
  q=label+' 2026-01-01 2026-01-02'
  found=retrieve(q,p)
  assert (metric in found['indexed_metrics'])==allowed
  if not allowed:assert not any(d.get('metric')==metric for d in found['documents'])
  result=ask(q,p,warehouse,mode='mock')
  assert result['behavior']==('answer' if allowed else 'refuse'),result
  if allowed:
   assert result['metric']==metric and result['result_type']==catalog[metric]['result_type']
   assert result['dimension_semantics']==catalog[metric]['dimension_semantics']

def test_stale_session_and_cache_namespace(warehouse):
 from agent.auth import policy_version
 from agent.session_auth import SessionContextForbiddenError
 from metrics.catalog import catalog_version
 from agent.retrieval import cache_key
 a=Principal('same','admin');b=Principal('same','ads')
 assert cache_key(a,'q','snapshot')!=cache_key(b,'q','snapshot')
 key=cache_key(a,'q','snapshot');assert catalog_version() in key and policy_version() in key
 first=ask('ctr 2026-01-01 2026-01-02',a,warehouse)
 stale=dict(first['plan'],catalog_version='old')
 assert ask('那按渠道',a,warehouse,session={'plan':stale})['behavior']!='answer'
 with pytest.raises(SessionContextForbiddenError):
  ask('那按渠道',b,warehouse,session={'plan':first['plan']})

def test_api_metrics_and_direct_calls(warehouse,monkeypatch):
 from fastapi.testclient import TestClient
 from agent.api import create_app
 monkeypatch.setenv('LLM_MODE','mock')
 with TestClient(create_app(root=warehouse.root,storage='local')) as client:
  for role in ('admin','finance','content','ads'):
   headers={'Authorization':'Bearer demo-'+role};allowed=role in ('admin','finance')
   names={m['name'] for m in client.get('/metrics',headers=headers).json()}
   assert (set(P1)<=names)==allowed
   for m in P1:
    response=client.post('/ask',headers=headers,json={'question':m+' 2026-01-01 2026-01-02'})
    assert response.status_code==200
    assert response.json()['behavior']==('answer' if allowed else 'refuse')
