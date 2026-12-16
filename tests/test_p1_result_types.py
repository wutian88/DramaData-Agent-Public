import pytest
from eval.compare import compare_rows
from metrics.catalog import result_type
@pytest.mark.parametrize('kind',['count','money','ratio'])
def test_type_tolerance_and_nonfinite(kind):
 tolerance={'count':0,'money':.01+1e-12,'ratio':1e-6}[kind]
 assert compare_rows([{'value':1+tolerance*.9}],[{'value':1}],kind)
 assert not compare_rows([{'value':1+tolerance*1.1+1e-10}],[{'value':1}],kind)
 assert not compare_rows([{'value':None}],[{'value':0}],kind)
 for value in (float('nan'),float('inf'),-float('inf')):
  assert not compare_rows([{'value':1}],[{'value':value}],kind)
  assert not compare_rows([{'value':value}],[{'value':1}],kind)
 with pytest.raises(ValueError):compare_rows([],[],kind='unknown')

def test_catalog_type_exact_legacy_mapping_and_new_ratios():
 for n in ('pay_rate','retention_d1','roas_d7','unlock_rate','ctr','retention_d7','roi_d7'):assert result_type(n)=='ratio'
 for n in ('dau','new_users','pay_users','play_count'):assert result_type(n)=='count'
 for n in ('gross_pay','refund_amount','net_pay_revenue','ad_revenue','ad_spend','cpa','arpu','arppu'):assert result_type(n)=='money'
 with pytest.raises(ValueError):result_type('missing')
