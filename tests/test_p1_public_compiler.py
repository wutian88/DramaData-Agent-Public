from datetime import date,timedelta
import pytest
from metrics.catalog import catalog
from metrics.sql import metric_sql
from agent.planner import parse_question
P1=['play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7']
@pytest.mark.parametrize('m',P1)
def test_public_p1_routes_and_window_boundaries(m):
 from metrics.sql import COMPILER_REGISTRY
 assert COMPILER_REGISTRY[m]=='p1'
 cap=86 if m=='retention_d7' else 87 if m=='roi_d7' else 93
 start='2025-12-01';end=(date.fromisoformat(start)+timedelta(days=cap-1)).isoformat();asof='2026-04-01'
 for d in [None,'dt','install_channel','install_campaign']:
  q=metric_sql(m,start,end,d,asof);assert 'SELECT' in q
  with pytest.raises(ValueError):metric_sql(m,start,(date.fromisoformat(end)+timedelta(days=1)).isoformat(),d,asof)
  with pytest.raises(ValueError):metric_sql(m,end,start,d,asof)
  with pytest.raises(ValueError):metric_sql(m,start,end,d,'2025-12-01')
 with pytest.raises(ValueError):metric_sql(m,start,end,'user_id',asof)
 assert parse_question(m+' '+start+' '+end,asof)['metric']==m
 with pytest.raises(ValueError):parse_question(m+' '+start+' '+(date.fromisoformat(end)+timedelta(days=1)).isoformat(),asof)
 if m=='retention_d7':assert ', 7)' in metric_sql(m,'2026-01-01','2026-01-02','dt','2026-01-14') or ',7)' in metric_sql(m,'2026-01-01','2026-01-02','dt','2026-01-14')

def test_old_routes_and_p1_private_limits_agree():
 from metrics.sql import COMPILER_REGISTRY
 from metrics.catalog import LEGACY_IDS,query_constraints
 assert all(COMPILER_REGISTRY[n]=='m1' for n in LEGACY_IDS)
 from metrics.p1 import metric_sql as private
 for n in P1:
  end=(date(2026,1,1)+timedelta(days=query_constraints(n)['max_query_days'])).isoformat()
  with pytest.raises(ValueError):private(n,'2026-01-01',end,None,'2026-06-01')
