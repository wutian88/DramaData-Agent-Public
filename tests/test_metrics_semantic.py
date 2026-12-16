import pytest

def test_additive_compiler_reads_yaml_expression(monkeypatch):
    from metrics.catalog import catalog
    from metrics.sql import metric_sql
    monkeypatch.setitem(catalog['gross_pay']['numerator'],'expr','COALESCE(SUM(amount_cents),0) / 200.0')
    assert '/ 200.0' in metric_sql('gross_pay','2026-01-01','2026-01-07')

def test_complex_strategy_reference_drift_rejected(monkeypatch):
    from metrics.catalog import catalog,validate_catalog
    monkeypatch.setitem(catalog['net_pay_revenue'],'strategy',{'kind':'net_difference','gross_metric':'ad_revenue','refund_metric':'refund_amount'})
    assert any('strategy' in str(e) for e in validate_catalog())
def test_semantic_strategy_cycles_are_rejected(monkeypatch):
    from metrics.catalog import catalog,validate_catalog
    monkeypatch.setitem(catalog['pay_rate']['strategy'],'numerator_metric','pay_rate')
    assert any('cycle' in str(error) for error in validate_catalog())
