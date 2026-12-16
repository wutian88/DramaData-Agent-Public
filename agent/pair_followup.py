"""Resolve explicit follow-ups using only the authenticated session's last plan."""
import re
from datetime import date, timedelta

from agent.demo_comparison import LABELS, METRIC, DATE
from agent.analysis_report import daily


def followup(text):
    return re.fullmatch(
        rf"改看(上周|本周|上月|本月|近[1-9][0-9]?天|{DATE}至{DATE})|"
        rf"同期改看{METRIC}和{METRIC}|再看上一期|再看去年同期", text.strip())


def resolve(text, previous):
    match = followup(text)
    if not match:
        return text
    plan = previous.get("pair")
    if not plan:
        raise ValueError("请先指定两个指标和日期范围")
    period, left, right = match.groups()
    start, end = (date.fromisoformat(plan[k]) for k in ("start", "end"))
    if not left:
        names = {code: name for name, code in LABELS.items()}
        left, right = (names[k] for k in plan["metrics"])
    if text.strip() == "再看上一期":
        span = end - start + timedelta(days=1)
        start, end = start - span, end - span
    elif text.strip() == "再看去年同期":
        start, end = (day.replace(year=day.year - 1) for day in (start, end))
    return f"{period or f'{start}至{end}'}{left}和{right}按天展示"


def changes(current, baseline, yearly):
    old = daily(baseline)
    rows = []
    for day, value in sorted(daily(current).items()):
        try:
            prior = day.replace(year=day.year - 1) if yearly else day - timedelta(days=1)
        except ValueError:
            continue
        base = old.get(prior)
        rate = None if base in (None, 0) or value is None else round((value / base - 1) * 100, 2)
        rows.append({"指标": current["metric"], "日期": str(day), "基期": str(prior),
                     "当前值": value, "基期值": base, "变化率 (%)": rate})
    return rows
