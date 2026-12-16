"""Local DramaData analysis workspace. Only trace references survive a rerun."""
import hashlib
import json

from agent.analysis_report import daily, report
from agent.dashboard import display, summarize, workbook
from agent.demo_comparison import channel_changes, parse_pair, query_pair
from app.session_feedback import classify_ask_response
import os
from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd
import streamlit as st


st.set_page_config(page_title="DramaData · 短剧经营分析", page_icon="◈", layout="wide")
st.html("""
<style>
.stApp {background:#f6f8fb;color:#152841}
[data-testid=stHeader] {background:transparent}
[data-testid=stMainBlockContainer] {max-width:1160px;padding:3.4rem 4% 4rem}
[data-testid=stSidebar] {background:#132941}
[data-testid=stSidebar] [data-testid=stMarkdownContainer] p,
[data-testid=stSidebar] label, [data-testid=stSidebar] summary {color:#e0ecf5}
[data-testid=stSidebar] [data-testid=stCaptionContainer] p {color:#aec6dc}
[data-testid=stSidebar] button[kind=secondary] {background:#1d3854;border-color:#35516e}
[data-testid=stSidebar] button[kind=secondary]:hover {border-color:#60d2bf}
[data-testid=stSidebar] [data-baseweb=select] div {color:#20384c;background:#edf3fb}
[data-testid=stSidebar] [data-baseweb=select] svg {fill:#20384c}
[data-testid=stMain] [data-testid=stText], [data-testid=stMain] [data-testid=stExpander] summary {color:#152841}
[data-testid=stMain] button[kind=secondary] {background:#fff;color:#16324c;border-color:#cbd9e6}
[data-testid=stMain] button[kind=secondary]:hover {background:#e6f5f2;color:#066c62}
[data-testid=stMain] button[kind=secondary]:disabled {color:#087b70;background:#e2f2ef}
[data-testid=stMain] [data-baseweb=input] input {color:#152841;background:#edf3fb}
[data-testid=stMain] [data-baseweb=input] input::placeholder {color:#526a84}
[data-testid=stSidebar] .stButton p {color:white!important}
[data-testid=stSidebar] [data-testid=stCaptionContainer] * {color:#becfe1!important}
[data-testid=stMetric] {background:white;border:1px solid #e1e7ee;padding:13px 18px;border-radius:14px}
[data-testid=stMetricValue] {font-size:1.36rem;font-weight:650}
[data-testid=stVerticalBlockBorderWrapper] {background:#fff;border-color:#e0e6ee}
button[kind=primary] {background:#087b70;color:white;border:1px solid #087b70}
button[kind=primary]:hover {background:#09675e;border-color:#09675e}
button[kind=primary]:disabled {opacity:.56;color:#fff}
.stButton button {border-radius:10px;min-height:42px}
.brand {font:700 25px system-ui;color:white;letter-spacing:-.7px;padding:0 0 12px}
.brand b {color:#6de3c4;margin-right:8px}
.kicker {color:#087b70;font:bold 12px system-ui;letter-spacing:2px;margin-bottom:5px}
h1 {letter-spacing:-1px;font-size:2rem!important;padding:.2rem 0!important}
h3 {font-size:1.13rem!important}
@media(max-width:700px){[data-testid=stMainBlockContainer]{padding:3.3rem 1rem}}
</style>
""")
roles = {"content": "内容运营", "ads": "广告投放", "finance": "财务审计", "admin": "管理员"}
labels = {"dau": "日活跃用户", "retention_d1": "次日留存率", "new_users": "新增用户",
          "gross_pay": "付费总额", "arppu": "付费用户平均收入", "ad_spend": "广告消耗"}
behavior_names = {"answer": "已回答", "clarify": "待澄清", "hitl": "人工复核",
                  "refuse": "已拒答", "guarded_refusal": "已拒答", "error": "未完成"}
METRIC_FIELD_NAMES = {
    "display_name": "指标中文名称",
    "name": "指标英文标识",
    "definition": "业务口径定义",
    "grain": "统计粒度",
    "synonyms": "同义词/别名",
    "time_additivity": "时间可加性",
    "reaggregation_rule": "跨周期重聚合规则",
    "dimensions_allowed": "支持拆分维度",
    "distinct_metric": "是否去重指标",
    "caveats": "注意事项与限制",
    "owner": "负责团队",
    "version": "口径版本",
}

state = st.session_state


def choose(sid=None, tid=None):
    state["sid"], state["tid"], state["draft"] = sid, tid, ""


def fill(text):
    state["draft"] = text


def show_daily(result, groups, base, headers):
    plan = result["plan"]
    metric = result["metric"]
    st.subheader("逐日对比")
    with st.container(horizontal=True):
        for code, label in (("dau", "日活"), ("new_users", "新增用户"), ("retention_d1", "次日留存率")):
            if code != metric:
                draft = f"{plan['start']} 到 {plan['end']} {label}按天展示"
                st.button("同期间查" + label, on_click=fill, args=(draft,))
    candidates = {r["trace_id"]: r for turns in groups.values() for r in turns
                  if r.get("metric") and r["behavior"] == "answer" and r["trace_id"] != result.get("trace_id")}
    reference = result.get("reference")
    if candidates and not reference:
        def title(tid):
            if not tid:
                return "仅本次结果"
            item = candidates[tid]
            return f"{labels.get(item['metric'], item['metric'])} · {datetime.fromtimestamp(item['created'], timezone(timedelta(hours=8))):%m/%d %H:%M} · {tid[:6]}"
        tid = st.selectbox("叠加历史记录（同批次按天查询）", ["", *candidates],
                           format_func=title, key="compare-" + result["trace_id"])
        if tid:
            try:
                response = httpx.get(base + "/trace/" + tid, headers=headers, timeout=10)
                ref = response.json() if response.status_code == 200 else {}
                if (ref.get("trace_id") != tid or ref.get("session_id") != candidates[tid]["session_id"]
                        or ref.get("metric") != candidates[tid]["metric"]):
                    raise ValueError("记录不可用，请重新选择。")
                reference = ref
            except (httpx.HTTPError, ValueError):
                st.warning("无法重新验证该记录，仅显示当前查询。")
    try:
        data = report(result, reference)
    except ValueError as error:
        st.warning(str(error))
        data = report(result)
    st.subheader("经营概览")
    st.caption(f"主指标 · {labels.get(metric, metric)}　 {plan['start']} 至 {plan['end']}")
    threshold = st.number_input("日环比提醒阈值（%）", min_value=1, max_value=1000, value=30,
                                help="演示规则，可按分析需要调整。按绝对值判断，达到阈值即提示。")
    summary = data["经营概览"] = summarize(data, threshold)
    last = summary["明细"][-1]
    change = last.get("日环比(%)")
    cards = st.columns(3)
    cards[0].metric("期末值", display(metric, last[metric]),
                    delta=f"{change:+.2f}%" if change is not None else None)
    cards[1].metric("有效天数", f"{summary['有效天数']} / {summary['总天数']}")
    cards[2].metric("波动提示", f"{summary['提示天数']} 天")
    for note in summary["摘要"]:
        st.write(note)
    if summary["提示天数"]:
        with st.expander("查看达到阈值的日期", expanded=True):
            for item in summary["明细"]:
                if item["标记"] in ("上升", "下降"):
                    st.text(f"{item['日期']}   {item['日环比(%)']:+.2f}%   "
                            f"{display(metric, item['日环比基数'])} → {display(metric, item[metric])}")
    st.caption("提示仅反映主指标变化。小基数可能放大变化率，请结合实际数值判断。")
    rows = data["逐日对比"]
    for code in dict.fromkeys(item["指标"] for item in data["来源"]):
        st.caption(labels.get(code, code))
        # Keep calendar gaps visible, never treat missing observations as zero.
        series = pd.Series({pd.Timestamp(r["日期"]): r[code] for r in rows}, dtype=float, name=code).asfreq("D")
        if series.count() > 1:
            st.line_chart(series.to_frame(), color="#087b70")
    changes = [r for r in rows if r["日环比(%)"] is not None]
    if changes:
        peak = max(changes, key=lambda r: abs(r["日环比(%)"]))
        if demo_compare and metric in ("dau", "new_users") and peak["日环比(%)"] != 0:
            if st.button("查看波动日渠道变化（查询两天）"):
                try:
                    data["渠道对照"] = channel_changes(httpx, base, headers, result, peak["日期"])
                    data["波动日期"] = peak["日期"]
                    st.dataframe(pd.DataFrame(data["渠道对照"]), hide_index=True, width="stretch")
                    st.caption("按变化量绝对值排序。缺失渠道保留空值，各渠道不可加，不能据此确定因果。")
                except (httpx.HTTPError, ValueError, KeyError):
                    st.warning("渠道对照不可用，原逐日结果已保留。")
    st.caption(data["说明"])
    st.dataframe(pd.DataFrame(summary["明细"]).rename(columns=labels), width="stretch", hide_index=True)
    st.download_button("下载 Excel 报告", workbook(data, labels), on_click="ignore",
                       file_name=f"DramaData-{metric}-{plan['end']}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    st.download_button("下载分析报告（JSON）", json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False),
                       file_name=f"DramaData-{metric}-{plan['end']}.json", mime="application/json", on_click="ignore")


with st.sidebar:
    st.html('<div class="brand"><b>◈</b> DramaData</div>')
    st.button("＋  新建会话", on_click=choose, width="stretch", type="primary")
    identity = st.selectbox("当前身份", list(roles), format_func=roles.get)
    with st.expander("连接与凭证"):
        base = st.text_input("后端 API 服务地址", os.getenv("AGENT_URL", "http://127.0.0.1:8018"),
                             disabled=bool(os.getenv("AGENT_URL"))).rstrip("/")
        token = st.text_input("API 访问凭证 (Token)", value="demo-" + identity,
                              type="password", key="token-" + identity)
        st.caption("预置凭证仅限本地演示。权限由服务端校验。")
    scope = (base, identity, hashlib.sha256(token.encode()).hexdigest())
    if state.get("scope") != scope:
        state["scope"] = scope
        choose()
    headers = {"Authorization": "Bearer " + token}
    st.caption("最近会话  /  最近 60 条记录")
    groups = {}
    can_refresh = False
    try:
        history = httpx.get(base + "/history", headers=headers, timeout=5)
        if history.status_code == 200:
            can_refresh = isinstance(history.json(), list)
            for row in history.json():
                groups.setdefault(row["session_id"], []).append(row)
            if not groups:
                st.caption("提交分析后，可在这里继续追问。")
        else:
            st.caption("历史不可用，请检查身份或连接。")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        st.caption("暂时无法读取历史。")
    for sid, turns in groups.items():
        last = turns[0]
        name = labels.get(last.get("metric")) or last.get("metric") or behavior_names.get(last["behavior"], "咨询")
        stamp = datetime.fromtimestamp(last["created"], timezone(timedelta(hours=8))).strftime("%m/%d %H:%M")
        st.button(f"{'● ' if sid == state.get('sid') else ''}{name} · {stamp} · {len(turns)} 轮",
                  key="history-" + sid, on_click=choose, args=(sid, last["trace_id"]), width="stretch")

st.html('<div class="kicker">DRAMADATA  /  ANALYTICS</div>')
st.title("短剧经营分析")
st.caption("从用户活跃、增长到留存，按当前身份查询仿真数仓。")
demo_compare = False
try:
    health = httpx.get(base + "/health", timeout=5).json()
    warehouse = health.get("warehouse") or {}
    demo_compare = (os.getenv("AGENT_COMPARISON_WORKFLOWS") == "1" and health.get("mode") == "mock"
                    and health.get("live_allowed") is False and warehouse.get("storage") == "local")
    cards = st.columns(3)
    cards[0].metric("数据截至", warehouse.get("data_as_of") or "待发布")
    cards[1].metric("数据仓库", {"local": "本地快照", "hdfs": "HDFS"}.get(warehouse.get("storage"), "未知"))
    cards[2].metric("问答模式", {"mock": "Mock 演示", "live": "Live 在线"}.get(health.get("mode"), "未知"))
except (httpx.HTTPError, ValueError, AttributeError):
    st.warning("服务暂不可用，请检查 API 和数仓发布状态。")

with st.container(border=True):
    st.subheader("继续追问" if state.get("sid") else "开始问数")
    question = st.text_input("业务问题输入", key="draft", label_visibility="collapsed",
                             placeholder="输入指标、日期与拆分方式，例如最近 7 天日活按天展示")
    examples = ["最近7天日活按天展示", "最近7天新增用户", "次日留存率怎么算"]
    if os.getenv("AGENT_COMPARISON_WORKFLOWS") == "1" and identity == "content":
        examples[1] = "2026-01-01 到 2026-01-07 日活按天展示"
    if identity == "ads":
        examples = ["最近7天广告消耗", "最近7天新增用户", "CPA 怎么算"]
    if demo_compare:
        if health.get("pair_api"):
            st.caption("整题对比 · 本地规则规划 · 两项指标读取同一批次，合并为一轮。")
        else:
            st.caption("相对日期以数仓发布日为准，双指标将分别提交。")
        st.button("上周日活与次日留存", on_click=fill, args=("上周日活与次日留存率按天对比",))
        st.button("对比日活与新增用户", on_click=fill, args=("2026-01-01 到 2026-01-07 日活和新增用户按天展示",))
    if state.get("sid"):
        examples = ["那按渠道拆一下", "那按天展示", "那最近7天呢"]
    with st.container(horizontal=True):
        for example in examples:
            st.button(example, on_click=fill, args=(example,))
        submit = st.button("开始智能分析", type="primary", disabled=not question.strip())

result = None
pair = None
if submit and demo_compare:
    try:
        from agent.pair_followup import followup
        pair = (health.get("pair_api") and followup(question)) or parse_pair(question, warehouse.get("data_as_of"))
    except ValueError:
        st.warning("请指定两个不同指标和有效日期范围。")
        submit = False
if submit and pair and not health.get("pair_api"):
    try:
        first, second = query_pair(httpx, base, headers, pair, state.get("sid"))
        state["sid"], state["tid"] = second["session_id"], second["trace_id"]
        state["compare-" + second["trace_id"]] = first["trace_id"]
        st.rerun()
    except (httpx.HTTPError, ValueError, KeyError):
        st.warning("双指标查询未完成，请检查权限、日期和历史记录。系统不会自动重试。")
elif submit:
    payload = {"question": question}
    if state.get("sid"):
        payload["session_id"] = state["sid"]
    endpoint = "/compare" if pair else "/ask"
    with st.spinner("正在校验双指标计划、核对口径并查询同一快照…" if pair else "正在校验权限并查询已发布数据…"):
        try:
            response = httpx.post(base + endpoint, json=payload, headers=headers, timeout=100)
            try:
                body = response.json()
            except ValueError:
                body = None
            decision = classify_ask_response(response.status_code, body)
            if response.status_code == 429:
                st.warning("当前查询名额已满，请稍后再提交。系统不会自动重试。")
            elif decision["kind"] == "session_forbidden":
                state["sid"], state["tid"] = None, None
                st.warning(decision["message"] + "。" + decision["hint"])
            elif pair and response.status_code != 200:
                reason = {403: "当前身份不能查询该组合", 409: "会话忙或数据版本已变化",
                          422: (body or {}).get("detail", "请检查日期和指标"), 502: "计划校验失败",
                          503: "数据或口径暂不可用"}.get(response.status_code, "请求未完成")
                st.warning(str(reason) + "。未展示部分结果，未自动重试。")
            elif response.status_code in (403, 404, 410):
                st.warning("当前会话不可续问，请检查权限或新建会话。")
            elif decision["kind"] != "ok":
                st.error(decision["message"])
            else:
                result = decision["result"]
                state["sid"], state["tid"] = result.get("session_id"), result.get("trace_id")
                if can_refresh and state["sid"] and state["tid"]:
                    st.rerun()  # Refresh the sidebar and retrieve the authorized trace; never replay POST.
        except (httpx.HTTPError, ValueError) as exc:
            st.error(f"连接或响应失败 · {type(exc).__name__}")
elif state.get("tid"):
    try:
        response = httpx.get(base + "/trace/" + state["tid"], headers=headers, timeout=10)
        if response.status_code == 200 and response.json().get("session_id") == state.get("sid"):
            result = response.json()
        else:
            st.warning("记录不可用或访问权限已变化，请选择其他会话。")
    except (httpx.HTTPError, ValueError):
        st.warning("暂时无法读取该轮记录。")

turns = groups.get(state.get("sid"), [])
if turns and not submit:
    with st.container(horizontal=True):
        for n, turn in enumerate(reversed(turns), 1):
            st.button(f"第 {n} 轮", key="turn-" + turn["trace_id"],
                      disabled=turn["trace_id"] == state.get("tid"), on_click=choose,
                      args=(turn["session_id"], turn["trace_id"]))
    if state.get("tid") != turns[0]["trace_id"]:
        st.caption("正在查看此前的记录。继续追问将使用会话最新成功的查询条件。")

if result:
    behavior = result.get("behavior")
    with st.container(border=True):
        st.subheader("分析结果")
        status = "部分回答" if result.get("partial") else behavior_names.get(behavior, "未完成")
        st.caption(f"{status}  ·  {result.get('elapsed_ms', '—')} ms  ·  批次 {result.get('published_batch') or '—'}")
        if result.get("route") == "pair":
            st.caption("已完成　" + "　→　".join(result["steps"]))
            st.text(" × ".join(labels.get(k, k) for k in result["pair_plan"]["metrics"]))
            st.caption("追问示例　改看上周 · 再看上一期 · 再看去年同期 · 同期改看日活和次日留存率")
            from agent.pair_followup import changes
            with st.expander("按指标查看日环比与同比"):
                yearly = st.checkbox("去年同日", key="year-" + result["trace_id"])
                baseline = result
                if yearly:
                    baseline = {}
                    ids = [t["trace_id"] for t in turns if t["trace_id"] != result["trace_id"]]
                    other = st.selectbox("选择同会话去年同期记录（可先追问“再看去年同期”）", ["", *ids])
                    if other:
                        try:
                            res = httpx.get(base + "/trace/" + other, headers=headers, timeout=10)
                            res.raise_for_status()
                            candidate = res.json()
                            if (candidate.get("session_id") == result["session_id"]
                                    and candidate.get("published_batch") == result["published_batch"]
                                    and candidate.get("pair_plan", {}).get("metrics") == result["pair_plan"]["metrics"]):
                                baseline = candidate
                        except (httpx.HTTPError, ValueError):
                            st.warning("历史记录不可用")
                if baseline:
                    st.dataframe(changes(result, baseline, yearly) +
                                 changes(result["reference"], baseline["reference"], yearly))
                    st.caption("基期缺失或为零时变化率留空。")
                else:
                    st.info("请选择同一批次、相同指标顺序的双指标记录。")
        if result.get("error_category") == "model_truncated":
            st.warning("模型输出达到长度上限，未获得完整查询计划。本次没有可用数值。")
        failed = set(result.get("partial_failures") or [])
        if "rag" in failed:
            st.warning("数据查询已完成，口径检索未完成。")
        if "workflow" in failed:
            st.warning("仅返回口径说明，数据查询未完成。")
        if behavior == "answer" and len(result.get("rows") or []) > 1:
            st.text(f"{labels.get(result.get('metric'), '查询结果')} · 共 {len(result['rows'])} 条记录")
            with st.expander("查看原始答复"):
                st.text(result.get("answer", ""))
        else:
            st.text(result.get("answer", ""))
        if behavior == "answer" and result.get("metric") and daily(result):
            show_daily(result, groups, base, headers)
        elif behavior == "answer" and result.get("rows"):
            frame = pd.DataFrame(result["rows"])
            if "dimension" in frame and frame["dimension"].astype(str).str.fullmatch(r"\d{4}-\d{2}-\d{2}").all():
                frame = frame.sort_values("dimension")
            frame = frame.rename(columns={"dimension": "维度", "value": "数值"})
            numeric = frame.select_dtypes(include="number").columns.tolist()
            dimensions = frame.select_dtypes(exclude="number").columns.tolist()
            if numeric and dimensions and len(frame) > 1:
                st.bar_chart(frame.set_index(dimensions[0])[numeric[:1]], color="#087b70")
            st.dataframe(frame, width="stretch", hide_index=True)
        if result.get("definition"):
            st.subheader("指标口径")
            st.text(result["definition"])
        all_sources = (result.get("citations") or []) + ((result.get("reference") or {}).get("citations") or [])
        citations = [c for c in all_sources if isinstance(c, dict)
                     and c.get("path") and c.get("chunk_id") and c.get("index_id")]
        if behavior in {"answer", "hitl"} and citations:
            st.subheader(f"口径来源（{len(citations)}）")
            for i, c in enumerate(citations, 1):
                loc = c.get("source_locator") or {}
                start, end = loc.get("start_line"), loc.get("end_line")
                lines = f" · 第 {start}–{end} 行" if type(start) is int and type(end) is int else ""
                st.text(f"{i}. {c['path']}{lines}")
                with st.expander(f"来源 {i} · 定位信息"):
                    st.text("段落 " + str(c.get("paragraph") or "未标注"))
                    st.text("文档块 " + str(c["chunk_id"]))
                    st.text("索引 " + str(c["index_id"]))
        elif behavior == "answer":
            st.caption("本次回答未附可定位的口径引用。")
        with st.expander("SQL 与查询计划"):
            st.code(result.get("sql") or "未执行查询", language="sql")
            st.json(result.get("plan", {}))
        with st.expander("执行追踪"):
            st.text("Trace ID  " + str(result.get("trace_id", "—")))
            st.json(result.get("trace", []))

with st.expander("指标目录 · 仅显示当前身份可用的指标"):
    if st.button("查询当前角色有权限的指标列表"):
        try:
            response = httpx.get(base + "/metrics", headers=headers, timeout=10)
            if response.status_code == 200:
                table = pd.DataFrame(response.json()).rename(columns=METRIC_FIELD_NAMES)
                st.dataframe(table, width="stretch", hide_index=True)
            else:
                st.warning("暂时无法读取指标目录。")
        except (httpx.HTTPError, ValueError):
            st.warning("暂时无法读取指标目录。")
st.caption("仿真数据仅用于工程验证。Mock 模式不代表真实模型表现。")
