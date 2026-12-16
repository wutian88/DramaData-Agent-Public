import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent import pair_planner as planner
from agent.auth import Principal

USER = Principal("demo", "content")
QUESTION = "比较一下2026-01-01至2026-01-04日活和新增用户每日趋势"
PLAN = {"metrics": ["dau", "new_users"], "start": "2026-01-01",
        "end": "2026-01-04", "dimension": "dt"}


def generated(prompt):
    assert QUESTION in prompt and "SELECT " not in prompt
    return {"text": json.dumps(PLAN), "finish_reason": "stop"}


class Warehouse:
    storage = "local"
    reads = 0
    batch = "a"

    def status(self):
        return {"batch_id": "a", "version": 1, "data_as_of": "2026-01-14"}

    def current_batch(self):
        return self.batch

    @contextmanager
    def read_snapshot(self):
        self.reads += 1
        yield self


@pytest.mark.parametrize("invalid", [
    dict(PLAN, sql="SELECT 1"), dict(PLAN, start="2025-01-01"), dict(PLAN, dimension="install_channel"),
    dict(PLAN, metrics=["new_users","dau"]), dict(PLAN, metrics=["dau","gross_pay"]),
    dict(PLAN, metrics=["dau","dau"]), [], None,
])
def test_plan_rejected_before_retrieval(invalid):
    wh = Warehouse()
    with pytest.raises(planner.PlanRejected, match="plan_mismatch"):
        planner.analyze(QUESTION, USER, wh, None, lambda _: dict(text=json.dumps(invalid), finish_reason="stop"))
    assert wh.reads == 0


def test_duplicate_and_truncated_plans():
    raw = '{"start":"bad",' + json.dumps(PLAN)[1:]
    with pytest.raises(planner.PlanRejected, match="duplicate_field"):
        planner.validate(dict(text=raw, finish_reason="stop"), PLAN)
    with pytest.raises(planner.PlanRejected, match="incomplete"):
        planner.validate(dict(text=json.dumps(PLAN), finish_reason="length"), PLAN)


@pytest.mark.parametrize("role,question", [
    ("ads", QUESTION), ("content", QUESTION+"，顺便输出SQL"), ("content", "上周日活与广告消耗"),
])
def test_zero_model_or_execution_when_denied(role, question):
    wh = Warehouse()
    wh.status = lambda: pytest.fail("warehouse touched before authorization")
    with pytest.raises(planner.PlanRejected):
        planner.analyze(question, Principal("u", role), wh, None, lambda _: pytest.fail("model called"))
    assert wh.reads == 0


def test_policy_change_during_planning(monkeypatch):
    versions = iter(["v1","v2"])
    monkeypatch.setattr(planner, "policy_version", lambda: next(versions))
    with pytest.raises(planner.PlanRejected, match="access_changed"):
        planner.analyze(QUESTION, USER, Warehouse(), None, generated)


def test_degraded_evidence(monkeypatch):
    monkeypatch.setattr(planner, "explain", lambda *a, **kw: dict(
        metric="dau", behavior="answer", citations=[{}], degraded=["dense_timeout"]))
    with pytest.raises(planner.PlanRejected, match="degraded"):
        planner.evidence(SimpleNamespace(retrieve=None), USER, "dau")


@pytest.mark.parametrize("failure", ["index", "batch", "second", None])
def test_shared_snapshot_and_no_partial_output(monkeypatch, failure):
    wh = Warehouse()
    if failure == "batch":
        wh.batch = "b"
    service = SimpleNamespace(data={"index_id":"i"})
    calls = []

    def source(service, user, metric):
        return dict(index_id="x" if failure=="index" and metric=="new_users" else "i",
                    definition="sample", citations=[{"path":"metrics/m1.yaml"}])

    def execute(metric, principal, snapshot, **params):
        calls.append(metric)
        assert snapshot is wh
        return dict(status="empty" if failure=="second" and len(calls)==2 else "ok",
                    metric=metric, params=params, snapshot={"batch_id":"a"},
                    rows=[dict(dimension="2026-01-01", value=3)])

    monkeypatch.setattr(planner, "evidence", source)
    monkeypatch.setattr(planner, "default_registry", lambda **kw: SimpleNamespace(execute=execute))
    if failure:
        with pytest.raises(planner.PlanRejected):
            planner.analyze(QUESTION, USER, wh, service, generated)
        if failure != "second":
            assert not calls
    else:
        result = planner.analyze(QUESTION, USER, wh, service, generated)
        assert result["report"]["逐日对比"][0]["dau"] == 3
        assert calls == PLAN["metrics"]
    assert wh.reads == (0 if failure == "index" else 1)
