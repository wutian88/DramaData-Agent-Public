from io import BytesIO
from zipfile import ZipFile
import xml.etree.ElementTree as ET

import pytest

from agent.dashboard import display, summarize, workbook
from agent.analysis_report import report


def sample(values):
    r = dict(metric="retention_d1", behavior="answer", published_batch="batch",
             definition="=1+1", trace_id="trace",
             plan=dict(start="2026-01-01", end="2026-01-05", dimension="dt"),
             rows=[dict(dimension=f"2026-01-0{i}", value=v) for i,v in values])
    return report(r)


def test_threshold_and_gaps():
    data = sample([(1, .5), (2, .65), (4, 0), (5, .7)])
    s = summarize(data, 30)
    assert (s["有效天数"], s["提示天数"]) == (4, 1)
    assert [r["标记"] for r in s["明细"]] == ["无可比基数", "上升", "缺数", "无可比基数", "无可比基数"]
    assert summarize(data, 31)["提示天数"] == 0
    assert display("retention_d1", .65) == "65.00%"
    assert display("dau", 100) == "100"
    with pytest.raises(ValueError):
        summarize(data, 0)


def test_missing_and_decline():
    assert summarize(sample([(2, None)]), 10)["有效天数"] == 0
    assert summarize(sample([(1, .5), (2, 0)]), 100)["明细"][1]["标记"] == "下降"


def test_workbook_safe_and_numeric():
    data = sample([(1, .5), (2, .65), (4, 0), (5, None)])
    data["经营概览"] = summarize(data, 30)
    data.update(波动日期="2026-01-02", 渠道对照=[{"安装渠道":"=1+2","当日":2}])
    with ZipFile(BytesIO(workbook(data, {}))) as book:
        sheets = [ET.fromstring(book.read(f"xl/worksheets/sheet{i}.xml")) for i in range(1,5)]
        assert all(sheet.find(".//{*}f") is None for sheet in sheets)
        assert sheets[1].find(".//{*}c[@r='B3']/{*}v").text == "0.5"
        assert float(sheets[1].find(".//{*}c[@r='D4']/{*}v").text) == .3
        assert sheets[1].find(".//{*}c[@r='B5']") is None
        assert sheets[2].find(".//{*}c[@r='B3']").get("t") == "s"
