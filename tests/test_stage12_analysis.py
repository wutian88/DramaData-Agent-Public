import sys
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from agent.analysis_report import daily, report


def sample(metric="dau", dates=("2024-02-28", "2024-02-29"), values=(8, 10)):
    return dict(metric=metric, behavior="answer", published_batch="a", session_id="sid",
                trace_id=metric, plan=dict(start=min(dates), end=max(dates), dimension="dt"),
                rows=[dict(dimension=k, value=v) for k, v in zip(dates, values)])


def test_comparison_workflows_are_opt_in():
    from agent.workflows import default_registry
    from agent.auth import Principal
    assert default_registry().metrics() == ['dau']
    registry = default_registry(comparison=True)
    assert registry.metrics() == ['dau', 'new_users', 'retention_d1']
    for metric in ('new_users', 'retention_d1'):
        denied = registry.execute(metric, Principal('fake', 'unknown'), None,
                                  start='2026-01-01', end='2026-01-07', dimension='dt')
        assert denied['status'] == 'unauthorized'


def test_calendar_alignment():
    rows = report(sample(), sample(dates=("2023-02-28",), values=(4,)))["逐日对比"]
    assert rows[0]["同比(%)"] == 100 and rows[1]["同比(%)"] is None
    assert rows[1]["日环比(%)"] == 25
    rows = report(sample(), sample("new_users", values=(7, 1)))["逐日对比"]
    assert rows[0]["new_users"] == 7 and rows[0]["dau"] == 8


@pytest.mark.parametrize("base", [None, 0, -1])
def test_invalid_base(base):
    assert report(sample(values=(base, 1)))["逐日对比"][1]["日环比(%)"] is None


def test_gap_and_invalid_rows():
    assert report(sample(dates=("2024-03-01", "2024-02-28")))["逐日对比"][1]["日环比(%)"] is None
    assert not daily(sample(dates=("2024-02-28",) * 2))
    assert not daily(sample(values=(1, float("nan"))))
    with pytest.raises(ValueError):
        report(sample(), sample(values=(1, 2)))
    with pytest.raises(ValueError):
        report(sample(), dict(sample(), published_batch="b"))
    with pytest.raises(ValueError):
        report(sample(), dict(sample(), behavior="refuse"))


def test_history_ui(monkeypatch):
    # AppTest replaces __main__; spawned validation workers must inherit pytest instead.
    monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])
    current, ref = sample(), sample("new_users", values=(7, 1))
    history = [dict(r, created=1700000000) for r in (current, ref)]
    posts = []
    denied = False

    def get(url, **kwargs):
        if url.endswith("/history"):
            return httpx.Response(200, json=history)
        if url.endswith("/new_users"):
            return httpx.Response(403 if denied else 200, json=ref)
        return httpx.Response(200, json=current)

    def post(url, **kwargs):
        posts.append(kwargs["json"])
        return httpx.Response(200, json=current)

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    app = AppTest.from_file(str(Path(__file__).parents[1]/"app/main.py"), default_timeout=25).run()
    next(t for t in app.text_input if t.label=="业务问题输入").input("按天日活").run()
    next(b for b in app.button if b.label=="开始智能分析").click().run()
    assert not app.exception
    next(s for s in app.selectbox if s.label.startswith("叠加")).select("new_users").run()
    assert "新增用户" in app.dataframe[0].value.columns
    assert len(app.get("download_button")) == 2
    assert any(m.label == "有效天数" and m.value == "2 / 2" for m in app.metric)
    denied = True
    next(b for b in app.button if b.label=="同期间查新增用户").click().run()
    assert "新增用户" not in app.dataframe[0].value.columns
    assert "2024-02-28 到 2024-02-29" in app.session_state["draft"]
    assert not app.exception and len(posts)==1
