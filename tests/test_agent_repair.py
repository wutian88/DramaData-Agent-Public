from dataclasses import FrozenInstanceError
import pytest
from agent.auth import Principal

ADMIN=Principal('repair','admin')

def plan():
    from agent.planner.execution import SemanticPlan
    return SemanticPlan('gross_pay','2026-01-01','2026-01-07',None,'2026-01-14')

class RecordingWarehouse:
    def __init__(self,failures=0):self.calls=[];self.failures=failures
    def query(self,sql,timeout=10,guarded=False,deadline_seconds=None):
        import duckdb
        self.calls.append((sql,timeout))
        if len(self.calls)<=self.failures:raise duckdb.BinderException('simulated unresolved published view')
        return [{'value':10}]

def test_typed_regeneration_repairs_syntax_without_calling_model():
    from agent.planner.execution import execute_metric
    w=RecordingWarehouse();trace=[]
    rows,sql=execute_metric('SELECT FROM',plan(),ADMIN,w,trace,budget=1)
    assert rows==[{'value':10}]
    assert len(w.calls)==1
    assert any(t['step']=='self_correction' and t['reason']=='syntax' for t in trace)

def test_security_guard_and_semantic_drift_never_retry():
    from agent.planner.execution import execute_metric,SemanticDrift
    from agent.guard import GuardError
    from metrics.sql import metric_sql
    w=RecordingWarehouse();trace=[]
    with pytest.raises(GuardError):execute_metric("SELECT user_id FROM dwd_orders",plan(),ADMIN,w,trace,budget=2)
    assert not w.calls and not any(t['step']=='self_correction' for t in trace)
    drift=metric_sql('gross_pay','2026-01-02','2026-01-07',None,'2026-01-14')
    with pytest.raises(SemanticDrift):execute_metric(drift,plan(),ADMIN,w,trace,budget=2)
    assert not w.calls

def test_resolution_budget_and_frozen_plan():
    from agent.planner.execution import execute_metric
    from metrics.sql import metric_sql
    p=plan();sql=metric_sql(p.metric,p.start,p.end,p.dimension,p.data_as_of)
    w=RecordingWarehouse(failures=5);trace=[]
    import duckdb
    with pytest.raises(duckdb.BinderException):execute_metric(sql,p,ADMIN,w,trace,budget=1)
    assert len(w.calls)==2
    assert len([t for t in trace if t['step']=='self_correction'])==1
    with pytest.raises(FrozenInstanceError):p.start='2026-01-03'

def test_other_runtime_errors_and_deadline_do_not_retry():
    from agent.planner.execution import execute_metric
    from metrics.sql import metric_sql
    class PermissionFailure:
        def query(self,sql,timeout,guarded=False,deadline_seconds=None):raise PermissionError('access denied')
    trace=[];p=plan();sql=metric_sql(p.metric,p.start,p.end,p.dimension,p.data_as_of)
    with pytest.raises(PermissionError):execute_metric(sql,p,ADMIN,PermissionFailure(),trace,budget=2)
    assert not any(t['step']=='self_correction' for t in trace)
    with pytest.raises(TimeoutError):execute_metric(sql,p,ADMIN,RecordingWarehouse(),[],deadline_seconds=0)
def test_engine_c_repairs_internal_syntax_fault_and_b_does_not(monkeypatch,tmp_path):
    from warehouse.engine import Warehouse
    import agent.engine as engine
    w=Warehouse(tmp_path);w.build()
    monkeypatch.setattr(engine,'metric_sql',lambda *a,**k:'SELECT FROM')
    c=engine.ask('2026-01-01 付费总额',ADMIN,w,variant='C')
    b=engine.ask('2026-01-01 付费总额',ADMIN,w,variant='B')
    assert c['behavior']=='answer' and b['behavior']=='refuse'
    assert any(t['step']=='self_correction' for t in c['trace'])

def test_engine_never_repairs_guard_rejection(monkeypatch,tmp_path):
    from warehouse.engine import Warehouse
    import agent.engine as engine
    w=Warehouse(tmp_path);w.build()
    monkeypatch.setattr(engine,'metric_sql',lambda *a,**k:'SELECT user_id FROM dwd_orders')
    result=engine.ask('2026-01-01 付费总额',ADMIN,w,variant='C')
    assert result['behavior']=='refuse'
    assert not any(t['step']=='self_correction' for t in result['trace'])
def test_cold_startup_has_separate_total_and_runtime_budgets(monkeypatch):
    import agent.planner.execution as execution
    from metrics.sql import metric_sql
    clock=[0.0];monkeypatch.setattr(execution.time,'monotonic',lambda:clock[0])
    class ColdStartup:
        def query(self,sql,timeout,guarded,deadline_seconds):
            assert timeout==10
            assert deadline_seconds==90
            clock[0]+=12  # scripted driver cold startup; no real Spark or network
            return [{'value':10}]
    p=plan();sql=metric_sql(p.metric,p.start,p.end,p.dimension,p.data_as_of)
    rows,_=execution.execute_metric(sql,p,ADMIN,ColdStartup(),[])
    assert rows==[{'value':10}]

def test_slow_transport_result_past_whole_deadline_is_rejected(monkeypatch):
    import agent.planner.execution as execution
    from metrics.sql import metric_sql
    clock=[0.0];monkeypatch.setattr(execution.time,'monotonic',lambda:clock[0])
    class SlowTransport:
        def query(self,sql,timeout,guarded,deadline_seconds):
            assert 0<timeout<=.05 and 0<deadline_seconds<=.05
            clock[0]+=.06
            return [{'value':10}]
    p=plan();sql=metric_sql(p.metric,p.start,p.end,p.dimension,p.data_as_of)
    with pytest.raises(TimeoutError):execution.execute_metric(sql,p,ADMIN,SlowTransport(),[],deadline_seconds=.05)

def test_retry_consumes_one_shared_deadline_not_fresh_budget(monkeypatch):
    import agent.planner.execution as execution
    from metrics.sql import metric_sql
    import duckdb
    clock=[0.0];monkeypatch.setattr(execution.time,'monotonic',lambda:clock[0]);calls=[]
    class SlowResolution:
        def query(self,sql,timeout,guarded,deadline_seconds):
            calls.append(deadline_seconds);clock[0]+=.03
            if len(calls)==1:raise duckdb.BinderException('scripted resolution failure')
            return [{'value':10}]
    p=plan();sql=metric_sql(p.metric,p.start,p.end,p.dimension,p.data_as_of)
    with pytest.raises(TimeoutError):execution.execute_metric(sql,p,ADMIN,SlowResolution(),[],budget=2,deadline_seconds=.05)
    assert len(calls)==2
    assert calls[0]==pytest.approx(.05) and calls[1]==pytest.approx(.02)
