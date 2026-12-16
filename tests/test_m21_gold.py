"""Hand-calculated cross-day fixture; no Agent or metric-template imports."""
import pytest
from eval.gold.m21 import compute
from m21_hand_fixture import fixture




@pytest.mark.parametrize('metric,expected',[('play_count',3),('unlock_rate',.5),('arpu',16/3),('arppu',7.5),('ctr',.1),('retention_d7',2/3),('roi_d7',1.)])
def test_independent_gold_hand_values(metric,expected):
    assert compute(fixture(),metric,'2026-01-01','2026-01-02','2026-01-09')[0]['value']==pytest.approx(expected)


def test_maturity_zero_denominator_and_group_reaggregation():
    data=fixture()
    assert compute(data,'retention_d7','2026-01-01','2026-01-02','2026-01-08')==[{'value':None}]
    rows=compute(data,'retention_d7','2026-01-01','2026-01-02','2026-01-08','dt')
    assert rows==[{'dimension':'2026-01-01','value':.5},{'dimension':'2026-01-02','value':None}]
    data['dwd_spend'][0]['clicks']=0;data['dwd_spend'][0]['impressions']=0
    assert compute(data,'ctr','2026-01-01','2026-01-02','2026-01-09','install_channel')==[{'dimension':'x','value':None},{'dimension':'y','value':.1}]
    # Total recomputes components; it is not a mean of group ratios.
    assert compute(data,'ctr','2026-01-01','2026-01-02','2026-01-09')==[{'value':.1}]
