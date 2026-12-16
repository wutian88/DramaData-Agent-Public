import pytest
from fastapi.testclient import TestClient

from agent.api import create_app
from agent import pair_planner

HEAD = {"Authorization": "Bearer demo-content"}
BODY = {"question": "2026-01-01 至 2026-01-02 日活和新增用户按天展示"}


class Local:
    storage = "local"

    def status(self):
        return dict(batch_id="test", version=1, data_as_of="2026-01-14")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for key in ("STAGE2_APP_DSN", "DRAMA_AUTH_CONFIG", "AGENT_PAIR_API"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("LLM_ALLOW_LIVE", "0")
    monkeypatch.setenv("ALLOW_DEMO_AUTH", "1")
    return dict(root=tmp_path, warehouse=Local())


def test_disabled_and_auth(setup):
    with TestClient(create_app(**setup)) as c:
        assert c.post("/compare", json=BODY).status_code == 401
        assert c.post("/compare", headers=HEAD, json=BODY).status_code == 404


def test_denied_never_plans(setup):
    setup["warehouse"].status = lambda: pytest.fail("warehouse accessed")
    with TestClient(create_app(**setup, pair_runtime=(None, lambda _: pytest.fail("call")))) as c:
        assert c.post("/compare", json=BODY, headers={"Authorization":"Bearer demo-ads"}).status_code == 403


def test_duplicate_metric_invalid(setup):
    with TestClient(create_app(**setup, pair_runtime=(None, None))) as c:
        response = c.post("/compare", headers=HEAD, json={"question":"上周日活和DAU"})
        assert response.status_code == 422
        assert response.json()["error_code"] == "PAIR_INPUT_INVALID"


def test_busy_release_and_no_partial_history(setup, monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_QUERIES", "1")
    def run(q, principal, warehouse, service, generate, slot):
        with slot():
            raise pair_planner.PlanRejected("workflow_failed")

    monkeypatch.setattr("agent.pair_route.analyze", run)
    with TestClient(create_app(**setup, pair_runtime=(None, None))) as c:
        for _ in range(2):
            r = c.post("/compare", headers=HEAD, json=BODY)
            assert r.status_code == 503 and r.json()["error_code"] == "PAIR_INCOMPLETE"
            assert "rows" not in r.json()
        assert c.get("/history", headers=HEAD).json() == []


def test_invalid_plan_no_history(setup):
    attempts = []
    def invalid(prompt):
        attempts.append(prompt)
        return dict(text='{"sql":"private"}', finish_reason="stop")

    with TestClient(create_app(**setup, pair_runtime=(None, invalid))) as c:
        response = c.post("/compare", json=BODY, headers=HEAD)
        assert response.status_code == 502 and "private" not in response.text
        assert response.headers["x-request-id"] == response.json()["request_id"]
        assert len(attempts) == 1 and c.get("/history", headers=HEAD).json() == []


def test_paired_trace_and_revocation(setup, monkeypatch):
    def run(q, principal, warehouse, service, generate, slot):
        with slot():
            parts = [dict(metric=k, behavior="answer", plan={"dimension":"dt"}, rows=[{"value":2}])
                     for k in ("dau","new_users")]
            return dict(plan=dict(metrics=["dau","new_users"]), parts=parts, batch="b")

    monkeypatch.setattr("agent.pair_route.analyze", run)
    with TestClient(create_app(**setup, pair_runtime=(None, None))) as c:
        response = c.post("/compare", json=BODY, headers=HEAD)
        assert response.status_code == 200
        result = response.json()
        tid = result["trace_id"]
        assert result["reference"]["trace_id"] == tid
        assert result["steps"] and result["published_batch"] == "b"
        assert c.get("/trace/"+tid, headers=HEAD).json() == result
        assert len(c.get("/history", headers=HEAD).json()) == 1
        assert c.get("/trace/"+tid, headers={"Authorization":"Bearer demo-ads"}).status_code == 403
        monkeypatch.setattr("agent.api.allowed_metric", lambda user, code: code == "new_users")
        assert c.get("/trace/"+tid, headers=HEAD).status_code == 403
        assert c.get("/history", headers=HEAD).json() == []
