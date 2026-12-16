"""Descriptive summaries and Excel snapshots of already authorized daily results."""
from datetime import date, timedelta
from io import BytesIO
import json

import xlsxwriter


def display(metric, value):
    if value is None:
        return "—"
    return f"{value:.2%}" if metric == "retention_d1" else f"{value:,.2f}".rstrip("0").rstrip(".")


def paired_notes(data, series):
    codes = list(dict.fromkeys(source["指标"] for source in data["来源"]))
    if len(codes) != 2:
        return []
    names = {"dau": "日活", "new_users": "新增用户", "retention_d1": "次日留存率"}
    notes = ["日活按活动日统计，新增与次日留存按安装日统计。"]
    for code in codes:
        valid = [r for r in series if r.get(code) is not None]
        note = f"{names.get(code, code)}在当前区间有 {len(valid)}/{len(series)} 天有效。"
        if len(valid) >= 2:
            first, last = valid[0], valid[-1]
            a, b = first[code], last[code]
            note += (f"{first['日期']} 为 {display(code, a)}，"
                     f"{last['日期']} 为 {display(code, b)}")
            if code == "retention_d1":
                note += f"，相差 {(b-a)*100:+.2f} 个百分点"
            elif a > 0:
                note += f"，首尾变化 {(b-a)/a:+.2%}"
            note += "。"
        notes.append(note)
    same = opposite = flat = 0
    for a, b in zip(series, series[1:]):
        if any(r.get(code) is None for r in (a, b) for code in codes):
            continue
        x, y = (b[c] - a[c] for c in codes)
        if x == 0 or y == 0:
            flat += 1
        elif (x > 0) == (y > 0):
            same += 1
        else:
            opposite += 1
    count = same + opposite + flat
    if count:
        notes.append(f"两项指标有 {count} 组相邻日期可比较，同向 {same} 组、反向 {opposite} 组、"
                     f"至少一项持平 {flat} 组。仅描述同步变化，不能推断因果。")
    else:
        notes.append("缺少两项指标均有值的相邻日期，无法比较变化方向。")
    return notes


def summarize(data, threshold):
    if not 0 < threshold <= 1000:
        raise ValueError("无效阈值")
    src = data["来源"][0]
    metric = src["指标"]
    start, end = (date.fromisoformat(src[k]) for k in ("开始", "结束"))
    days = (end - start).days + 1
    if not 1 <= days <= 93:
        raise ValueError("日期范围超出限制")
    lookup = {r["日期"]: r for r in data["逐日对比"]}
    series = []
    for i in range(days):
        day = (start + timedelta(days=i)).isoformat()
        r = dict(lookup.get(day, {"日期": day, metric: None}))
        pct = r.get("日环比(%)")
        r["标记"] = ("缺数" if r[metric] is None else "无可比基数" if pct is None
                   else "上升" if pct >= threshold else "下降" if pct <= -threshold else "阈值内")
        series.append(r)
    valid = [r for r in series if r[metric] is not None]
    alerts = [r for r in series if r["标记"] in ("上升", "下降")]
    notes = []
    if valid:
        latest = valid[-1]
        peak = max(valid, key=lambda r: r[metric])
        notes.append(f"最近有值日 {latest['日期']} 为 {display(metric, latest[metric])}。"
                     f"区间最高值为 {display(metric, peak[metric])}，首次出现在 {peak['日期']}。")
    if days > len(valid):
        notes.append(f"{days - len(valid)} 天缺数或尚未成熟，未按零计算。")
    comparable = sum(r.get("日环比(%)") is not None for r in series)
    notes.append(f"可比较 {comparable} 天，日环比绝对值达到 {threshold}% 的有 {len(alerts)} 天。"
                 if comparable else "没有可计算日环比的日期，无法判断波动。")
    if alerts:
        r = max(alerts, key=lambda item: abs(item["日环比(%)"]))
        notes.append(f"{r['日期']} 变化最明显，从 {display(metric, r['日环比基数'])} 变为 "
                     f"{display(metric, r[metric])}，日环比 {r['日环比(%)']:+.2f}%。")
    notes.extend(paired_notes(data, series))
    return {"阈值(%)": threshold, "有效天数": len(valid), "总天数": days,
            "提示天数": len(alerts), "摘要": notes, "明细": series}


def workbook(data, labels):
    buf = BytesIO()
    summary = data["经营概览"]
    src = data["来源"][0]
    metric = src["指标"]
    with xlsxwriter.Workbook(buf, {"in_memory": True, "strings_to_formulas": False,
                                  "strings_to_urls": False}) as book:
        title = book.add_format(dict(bold=True, font_size=15, font_color="white", bg_color="#132941", valign="vcenter"))
        head = book.add_format(dict(bold=True, font_color="white", bg_color="#087B70", valign="vcenter"))
        text = book.add_format(dict(text_wrap=True, valign="vcenter", font_color="#193750"))
        pct = book.add_format(dict(num_format="0.00%;[Red]-0.00%;0.00%"))
        alert = book.add_format(dict(bg_color="#FFE9C8", font_color="#8D4400", bold=True))

        def table(name, keys, rows, widths, rates=()):
            sheet = book.add_worksheet(name)
            sheet.hide_gridlines(2)
            sheet.freeze_panes(2, 1)
            sheet.merge_range(0, 0, 0, len(keys)-1, "DramaData   /   " + name, title)
            sheet.set_row(0, 32)
            sheet.set_row(1, 24)
            for col, (key, width) in enumerate(zip(keys, widths)):
                sheet.set_column(col, col, width)
                sheet.write_string(1, col, labels.get(key, key), head)
            for i, row in enumerate(rows, 2):
                sheet.set_row(i, 56 if name in ("经营概览", "数据来源") else 23)
                for j, key in enumerate(keys):
                    value = row.get(key)
                    if value is None:
                        continue
                    if isinstance(value, (dict, list)):
                        value = json.dumps(value, ensure_ascii=False)
                    if key in rates:
                        sheet.write_number(i, j, value / 100 if key.endswith("(%)") else value, pct)
                    elif isinstance(value, str):
                        style = alert if key == "标记" and value in ("上升", "下降") else text
                        sheet.write_string(i, j, value, style)
                    else:
                        sheet.write(i, j, value)
            if rows:
                sheet.autofilter(1, 0, len(rows)+1, len(keys)-1)
            return sheet

        overview = [["主指标", labels.get(metric, metric)], ["统计期间", f"{src['开始']} 至 {src['结束']}"],
                    ["有效天数", f"{summary['有效天数']} / {summary['总天数']}"],
                    ["波动提示", f"日环比绝对值 ≥ {summary['阈值(%)']}%，共 {summary['提示天数']} 天"]]
        overview.extend(["分析", note] for note in summary["摘要"])
        overview.append(["计算说明", data["说明"]])
        table("经营概览", ["项目", "内容"], [dict(项目=k, 内容=v) for k,v in overview], [21, 82])
        codes = list(dict.fromkeys(s["指标"] for s in data["来源"]))
        keys = ["日期", *codes, "日环比基数", "日环比(%)", "同比基数", "同比(%)", "标记"]
        rates = {"retention_d1", "日环比(%)", "同比(%)"}
        if metric == "retention_d1":
            rates.update(["日环比基数", "同比基数"])
        table("逐日对比", keys, summary["明细"], [19]*len(keys), rates)
        if data.get("渠道对照"):
            rows = [dict(r, 波动日期=data["波动日期"]) for r in data["渠道对照"]]
            table("渠道对照", ["波动日期","安装渠道","前日","当日","变化量"], rows, [19,28,16,16,16])
        table("数据来源", ["指标","开始","结束","批次","追踪编号","口径","引用"],
              data["来源"], [20,16,16,26,39,52,68])
    return buf.getvalue()
