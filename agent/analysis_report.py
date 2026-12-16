"""Local comparisons of explicitly selected, authorized daily results."""
from datetime import date, timedelta
import math


def daily(result):
    plan = result.get("plan") or {}
    if result.get("behavior") != "answer" or plan.get("dimension") != "dt":
        return {}
    values = {}
    try:
        for row in result["rows"]:
            key = date.fromisoformat(row["dimension"])
            value = row["value"]
            if key in values or not plan["start"] <= key.isoformat() <= plan["end"]:
                return {}
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                return {}
            values[key] = value
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}
    return values


def compare(current, reference=None):
    series = daily(current)
    if not series:
        return []
    metric = current["metric"]
    previous = dict(series)
    other = {}
    if reference is not None:
        other = daily(reference)
        if not other or not current.get("published_batch") or current["published_batch"] != reference.get("published_batch"):
            raise ValueError("仅支持同一发布批次的按天查询。")
        if metric == reference["metric"]:
            if any(previous[k] != other[k] for k in series.keys() & other.keys()):
                raise ValueError("同日数值冲突，请核对查询条件。")
            previous.update(other)
        elif not series.keys() & other.keys():
            raise ValueError("不同指标需要有重叠日期。")
    rows = []
    for day, value in sorted(series.items()):
        row = {"日期": day.isoformat(), metric: value}
        if other and metric != reference["metric"]:
            row[reference["metric"]] = other.get(day)
        yesterday = previous.get(day - timedelta(days=1)) if day > date.min else None
        try:
            last_year = previous.get(day.replace(year=day.year - 1))
        except ValueError:  # No calendar counterpart for February 29.
            last_year = None
        for label, base in (("日环比", yesterday), ("同比", last_year)):
            row[label + "基数"] = base
            row[label + "(%)"] = (round((value - base) / base * 100, 4)
                                 if value is not None and base is not None and base > 0 else None)
        rows.append(row)
    return rows


def report(result, reference=None):
    def source(r):
        plan = r.get("plan") or {}
        return {"指标": r["metric"], "开始": plan.get("start"), "结束": plan.get("end"),
                "批次": r.get("published_batch"), "追踪编号": r.get("trace_id"),
                "口径": r.get("definition"), "引用": [
                    {k: c.get(k) for k in ("path", "chunk_id", "index_id", "source_locator")}
                    for c in r.get("citations") or [] if isinstance(c, dict)]}
    rows = compare(result, reference)
    if not rows:
        raise ValueError("需要有效的按天查询。")
    return {"来源": [source(r) for r in (result, reference) if r is not None],
            "说明": "日环比基于前一自然日，同比基于上年同日。缺数或基数非正时不计算变化率。",
            "逐日对比": rows}
