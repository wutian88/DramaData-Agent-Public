import pytest

from agent.demo_comparison import parse_pair
from agent.dashboard import summarize


@pytest.mark.parametrize("question,start,end", [
    ("帮我看看上周的DAU与新增用户走势", "2025-12-29", "2026-01-04"),
    ("日活和新增用户最近7天的每日趋势", "2025-12-31", "2026-01-06"),
    ("请比较本周日活和新增用户按天展示", "2026-01-05", "2026-01-06"),
    ("本月日活和新增用户", "2026-01-01", "2026-01-06"),
    ("上个月日活以及新增用户", "2025-12-01", "2025-12-31"),
    ("2026年1月1日到2026年1月5日日活与新增用户", "2026-01-01", "2026-01-05"),
])
def test_period(question, start, end):
    pair = parse_pair(question, "2026-01-06")
    assert [code for code, _ in pair] == ["dau", "new_users"]
    assert all(prompt.startswith(f"{start} 到 {end} ") for _, prompt in pair)


@pytest.mark.parametrize("period", ["近0天", "过去88天", "2026-01-01至2026-01-07"])
def test_invalid_window(period):
    with pytest.raises(ValueError):
        parse_pair(period + "日活与新增用户", "2026-01-06")


def test_no_partial_parse():
    assert parse_pair("上周日活和新增用户以及广告消耗", "2026-01-06") is None
    assert parse_pair("最近7天日活和新增用户按渠道", "2026-01-06") is None
    with pytest.raises(ValueError):
        parse_pair("上周日活与新增用户")


def test_missing_dates_not_bridged():
    data = {"来源": [{"指标":"dau", "开始":"2026-01-01", "结束":"2026-01-06"},
                   {"指标":"retention_d1"}],
            "逐日对比": [dict(日期=f"2026-01-0{day}", dau=a, retention_d1=b)
                         for day,a,b in [(1,0,.4),(2,2,.5),(3,1,.6),(4,1,.7),(6,2,.8)]]}
    notes = " ".join(summarize(data, 30)["摘要"])
    assert "同向 1 组、反向 1 组、至少一项持平 1 组" in notes
    assert "+40.00 个百分点" in notes and "5/6 天有效" in notes
