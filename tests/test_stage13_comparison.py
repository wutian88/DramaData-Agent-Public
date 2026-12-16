import sys
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from agent.demo_comparison import channel_changes, parse_pair, query_pair

QUESTION = "2026-01-01 到 2026-01-07 日活和新增用户按天展示"


def test_parser():
    assert [m for m, _ in parse_pair(QUESTION)] == ["dau", "new_users"]
    assert parse_pair(QUESTION + "和付费总额") is None
    assert parse_pair("日活怎么算") is None
    with pytest.raises(ValueError):
        parse_pair(QUESTION.replace("新增用户", "日活"))
    with pytest.raises(ValueError):
        parse_pair(QUESTION.replace("01-07", "02-30"))


def respond(body):
    return httpx.Response(200, json=body, request=httpx.Request("GET", "http://test"))


def test_denied_before_execution(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: respond([{"name": "dau"}]))
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("unexpected query"))
    with pytest.raises(ValueError, match="身份"):
        query_pair(httpx, "", {}, parse_pair(QUESTION), None)


def test_channel_gap(monkeypatch):
    def post(url, json, **kw):
        day = json["question"].split()[0]
        rows = [{"dimension": "a", "value": 3}]
        if day.endswith("02"):
            rows = [{"dimension": "a", "value": 1}, {"dimension": "b", "value": 2}]
        return respond(dict(metric="dau", behavior="answer", published_batch="v", rows=rows,
                            plan=dict(start=day, end=day, dimension="install_channel")))
    monkeypatch.setattr(httpx, "post", post)
    result = {"metric": "dau", "published_batch": "v"}
    rows = channel_changes(httpx, "", {}, result, "2026-01-02")
    assert [r["变化量"] for r in rows] == [-2, None]
    with pytest.raises(ValueError):
        channel_changes(httpx, "", {}, dict(result, published_batch="other"), "2026-01-02")


def test_ui_pair(monkeypatch):
    monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])
    monkeypatch.setenv("AGENT_COMPARISON_WORKFLOWS", "1")
    records = {}

    def get(url, **kw):
        if url.endswith("/health"):
            return respond(dict(mode="mock", live_allowed=False, warehouse=dict(storage="local")))
        if url.endswith("/history"):
            return respond(list(records.values())[::-1])
        if url.endswith("/metrics"):
            return respond([dict(name="dau"), dict(name="new_users")])
        return respond(records[url.split("/")[-1]])

    def post(url, json, **kw):
        code = "new_users" if "新增用户" in json["question"] else "dau"
        assert code not in records
        if records:
            assert json["session_id"] == "session"
        records[code] = dict(trace_id=code, session_id="session", created=1700000000,
                             behavior="answer", metric=code, published_batch="b",
                             plan=dict(start="2026-01-01", end="2026-01-07", dimension="dt"),
                             rows=[dict(dimension=f"2026-01-0{i}", value=i) for i in range(1, 8)])
        return respond(records[code])

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    app = AppTest.from_file(str(Path(__file__).parents[1]/"app/main.py"), default_timeout=25).run()
    for label in ["对比日活与新增用户", "开始智能分析"]:
        next(b for b in app.button if b.label == label).click().run()
    assert not app.exception and len(records) == 2
    assert {"日活跃用户", "新增用户"} <= set(app.dataframe[0].value.columns)
    assert any("渠道变化" in b.label for b in app.button)
