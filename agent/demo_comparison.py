"""Explicit two-query comparisons for the local, mock analysis workspace."""
from datetime import date, timedelta
import re

from agent.analysis_report import daily

LABELS = {"日活": "dau", "日活跃用户": "dau", "新增用户": "new_users", "次日留存率": "retention_d1"}
DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
METRIC = "(" + "|".join(LABELS) + ")"


def pair_intent(question):
    """Recognize only two allowlisted metrics and one unambiguous window."""
    text = re.sub(r"\s+", "", question)
    text = re.sub(r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日",
                  lambda m: f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}", text)
    text = re.sub(r"(?i)dau", "日活", text)
    text = re.sub(r"^(?:请帮我|帮我|请)?(?:看看|查看|对比一下|比较一下|对比|比较)?", "", text)
    window = rf"(?:{DATE}(?:到|至|~|～){DATE}|(?:最近|近|过去)[0-9]{{1,3}}天|上周|本周|上个月|上月|本月)"
    metrics = rf"{METRIC}(?:和|与|、|以及){METRIC}"
    ending = r"(?:的)?(?:按天展示|每日趋势|按天对比|逐日对比|每日对比|趋势|走势|按天看)?[？?。]?"
    match = re.fullmatch(rf"({window})[，,]?(?:的)?(?:对比|比较)?{metrics}{ending}", text)
    if match:
        period, first, second = match.groups()
    else:
        match = re.fullmatch(rf"{metrics}[，,]?({window}){ending}", text)
        if not match:
            return None
        first, second, period = match.groups()
    if LABELS[first] == LABELS[second]:
        raise ValueError("请选择两个不同指标。")
    return period, first, second


def parse_pair(question, as_of=None):
    intent = pair_intent(question)
    if not intent:
        return None
    period, first, second = intent
    dates = re.findall(DATE, period)
    if dates:
        start, end = map(date.fromisoformat, dates)
    else:
        if not as_of:
            raise ValueError("暂时没有已发布的数据日期。")
        end = date.fromisoformat(as_of)
        if period.endswith("天"):
            start = end - timedelta(days=int(re.search(r"[0-9]+", period)[0]) - 1)
        elif period.endswith("周"):
            start = end - timedelta(days=end.weekday())
            if period == "上周":
                end = start - timedelta(days=1)
                start -= timedelta(days=7)
        else:
            if period != "本月":
                end = end.replace(day=1) - timedelta(days=1)
            start = end.replace(day=1)
    if not 0 <= (end - start).days < 87 or (as_of and end > date.fromisoformat(as_of)):
        raise ValueError("请选择已发布范围内的日期，最多 87 天。")
    return [(LABELS[name], f"{start} 到 {end} {name}按天展示") for name in (first, second)]


def query_pair(client, base, headers, pair, session_id):
    catalog = client.get(base + "/metrics", headers=headers, timeout=5)
    catalog.raise_for_status()
    visible = {entry["name"] for entry in catalog.json()}
    if not all(metric in visible for metric, _ in pair):
        raise ValueError("当前身份无法查询该组合，未执行查询。")
    results = []
    for metric, prompt in pair:
        payload = {"question": prompt}
        if session_id:
            payload["session_id"] = session_id
        response = client.post(base + "/ask", headers=headers, json=payload, timeout=100)
        response.raise_for_status()
        data = response.json()
        bounds = re.findall(DATE, prompt)
        plan = data.get("plan") or {}
        if ([plan.get("start"), plan.get("end")] != bounds or not daily(data) or data.get("metric") != metric or not data.get("published_batch")
                or not data.get("trace_id") or not data.get("session_id")
                or (session_id and data["session_id"] != session_id)):
            raise ValueError("未取得两份可对比的逐日结果，请检查日期、权限和历史记录。")
        if results and data["published_batch"] != results[0]["published_batch"]:
            raise ValueError("查询期间发布批次有变化，未合并结果。")
        session_id = data["session_id"]
        results.append(data)
    return results


def channel_changes(client, base, headers, result, peak):
    metric = result["metric"]
    if metric not in ("dau", "new_users") or not result.get("published_batch"):
        raise ValueError("当前指标不支持渠道对照。")
    label = "日活" if metric == "dau" else "新增用户"
    day = date.fromisoformat(peak)
    values = []
    for when in (day - timedelta(days=1), day):
        response = client.post(base + "/ask", headers=headers, timeout=100,
                               json={"question": f"{when} {label}按渠道展示"})
        response.raise_for_status()
        data = response.json()
        plan = data.get("plan") or {}
        if (data.get("behavior") != "answer" or data.get("metric") != metric
                or data.get("published_batch") != result["published_batch"]
                or plan.get("dimension") != "install_channel"
                or plan.get("start") != when.isoformat() or plan.get("end") != when.isoformat()):
            raise ValueError("日期、权限或批次不一致，无法对照。")
        points = {}
        for row in data.get("rows") or []:
            channel = row["dimension"]
            if channel in points or not channel or type(row["value"]) is not int:
                raise ValueError("渠道数据不完整。")
            points[channel] = row["value"]
        if not points:
            raise ValueError("渠道数据为空。")
        values.append(points)
    before, after = values
    rows = []
    for channel in sorted(before.keys() | after.keys()):
        a, b = before.get(channel), after.get(channel)
        rows.append({"安装渠道": channel, "前日": a, "当日": b,
                     "变化量": b - a if a is not None and b is not None else None})
    return sorted(rows, key=lambda r: abs(r["变化量"]) if r["变化量"] is not None else -1, reverse=True)
