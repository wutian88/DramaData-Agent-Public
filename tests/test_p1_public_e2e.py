import json
import pytest
from agent.auth import Principal
from agent.engine import ask
from metrics.catalog import catalog
from eval.gold.m21 import compute
from eval.gold.compute import read_dwd
from eval.compare import compare_rows
from warehouse.engine import Warehouse
P1=['play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7']
@pytest.fixture(scope='module')
def warehouse(tmp_path_factory):
 w=Warehouse(tmp_path_factory.mktemp('p1e2e'),storage='local');w.build();return w
@pytest.mark.parametrize('metric',P1)
@pytest.mark.parametrize('dimension',[None,'dt','install_channel','install_campaign'])
@pytest.mark.parametrize('role',['admin','finance'])
def test_public_ask_all_p1_values_and_metadata(warehouse,metric,dimension,role):
 data=read_dwd(warehouse);suffix={None:'','dt':' 按天','install_channel':' 按渠道','install_campaign':' 按计划'}[dimension]
 answer=ask(metric+' 2026-01-01 2026-01-02'+suffix,Principal('test-'+role,role),warehouse)
 expected=compute(data,metric,'2026-01-01','2026-01-02',warehouse.status()['data_as_of'],dimension)
 assert answer['behavior']=='answer',answer
 assert answer['plan']['dimension']==dimension and answer['plan']['metric']==metric
 assert answer['result_type']==catalog[metric]['result_type']
 assert compare_rows(answer['rows'],expected,kind=answer['result_type'])
 # Keep the stricter original P1 mathematical cross-check as well.
 got=sorted(answer['rows'],key=lambda r:str(r.get('dimension')))
 for a,b in zip(got,expected):
  if b['value'] is None:assert a['value'] is None
  else:assert a['value']==pytest.approx(b['value'],rel=1e-8,abs=1e-9)

@pytest.mark.parametrize('dimension',['user_id','drama_id','episode_id','event_type','SUM(amount_cents)','city','城市','渠道、城市'])
def test_public_unknown_dimension_never_silently_ignored(warehouse,dimension):
 r=ask('play_count 2026-01-01 2026-01-02 按'+dimension,Principal('test','admin'),warehouse)
 assert r['behavior']!='answer'

def test_mock_eval_reports_exclude_question_bodies(warehouse,tmp_path,monkeypatch):
 import eval.run_eval as module
 sentinel='synthetic-body-must-not-leave-local-memory'
 case=dict(id='synthetic-redaction',question='dau 2026-01-01 2026-01-02 '+sentinel,identity='admin',split='dev',difficulty='easy',expected_behavior='answer',expected_metric='dau',expected_dimension=None,start='2026-01-01',end='2026-01-02')
 monkeypatch.setattr(module,'dataset',lambda split:[case])
 module.run(warehouse,mode='mock',split='dev',variants=['B'],output_dir=tmp_path)
 for p in tmp_path.iterdir():
  text=p.read_text(encoding='utf-8');assert sentinel not in text
  assert '"question"' not in text


def test_explicit_date_dimension_is_daily(warehouse):
 r=ask('play_count 2026-01-01 2026-01-02 按日期',Principal('test','admin'),warehouse)
 assert r['behavior']=='answer' and r['plan']['dimension']=='dt'


@pytest.mark.parametrize('metric',['play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7'])
def test_public_ask_obeys_p1_maximum_not_legacy87(warehouse,metric,monkeypatch):
 from datetime import date,timedelta
 import agent.engine as engine
 # Optional isolated negative control; never a production feature switch.
 import os
 if os.getenv('TASK_C_WINDOW_NEGATIVE_CONTROL')=='1':monkeypatch.setattr(engine,'LEGACY_IDS',set(catalog))
 cap=86 if metric=='retention_d7' else 87 if metric=='roi_d7' else 93
 end=warehouse.status()['data_as_of'];start=(date.fromisoformat(end)-timedelta(days=cap-1)).isoformat()
 answer=ask(metric+' '+start+' '+end,Principal('window','admin'),warehouse)
 assert answer['behavior']=='answer',(metric,cap,answer['behavior'])
 assert answer['plan']['start']==start and answer['plan']['end']==end
 before=(date.fromisoformat(start)-timedelta(days=1)).isoformat()
 assert ask(metric+' '+before+' '+end,Principal('window','admin'),warehouse)['behavior']!='answer'


def test_old_public_ask_retains87_despite_catalog93(warehouse):
 from datetime import date,timedelta
 end=warehouse.status()['data_as_of'];start=(date.fromisoformat(end)-timedelta(days=86)).isoformat()
 assert ask('dau '+start+' '+end,Principal('window','admin'),warehouse)['behavior']=='answer'
 assert ask('dau '+(date.fromisoformat(start)-timedelta(days=1)).isoformat()+' '+end,Principal('window','admin'),warehouse)['behavior']=='clarify'
