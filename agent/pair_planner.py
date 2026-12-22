"""Opt-in whole-question planner. No public API or default model activation."""
from contextlib import nullcontext
from datetime import date
import json

from agent.analysis_report import report
from agent.auth import allowed_metric, policy_version
from agent.data_checks import use_data_check_pipeline
from agent.demo_comparison import LABELS, pair_intent, parse_pair
from agent.knowledge.answer import explain
from agent.knowledge.evaluation import validate_source_citation
from agent.workflows import default_registry
from metrics.catalog import catalog, catalog_version


class PlanRejected(ValueError):
    pass


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise PlanRejected("duplicate_field")
    return obj


def _check_question(question, principal):
    if not isinstance(question, str) or not 0 < len(question) <= 512:
        raise PlanRejected("unsupported_question")
    intent = pair_intent(question)
    if not intent or not all(allowed_metric(principal, LABELS[name]) for name in intent[1:]):
        raise PlanRejected("unsupported_or_denied")


def prepare(question, principal, as_of):
    """Resolve dates against the published snapshot, after checking permissions."""
    date.fromisoformat(as_of)
    _check_question(question, principal)
    pair = parse_pair(question, as_of)
    start, _, end = pair[0][1].split()[:3]
    expected = dict(metrics=[code for code, _ in pair], start=start, end=end, dimension="dt")
    options = {label: code for label, code in LABELS.items() if allowed_metric(principal, code)}
    prompt = (
        '从完整问题提取两个指标的逐日查询计划。只返回一个 JSON 对象。'
        '仅允许字段 metrics（按问题出现顺序的两个指标 ID 数组）、start、end（含首尾的 YYYY-MM-DD 字符串）、'
        'dimension（固定字符串 dt）。不要生成 SQL、解释或 Markdown。'
        '周一为一周开始，最近 N 天含数据截止日。'
        + json.dumps(dict(as_of=as_of, allowed=options, question=question), ensure_ascii=False)
    )
    return prompt, expected


def validate(generated, expected):
    if generated.get("finish_reason") != "stop":
        raise PlanRejected("incomplete_plan")
    text = generated.get("text")
    if not isinstance(text, str) or len(text) > 2048:
        raise PlanRejected("invalid_plan")
    try:
        plan = json.loads(text, object_pairs_hook=_unique)
    except (json.JSONDecodeError, RecursionError):
        raise PlanRejected("invalid_json") from None
    if plan != expected:
        raise PlanRejected("plan_mismatch")
    return plan


def evidence(service, principal, code):
    query = catalog[code]["display_name"] + "的定义是什么"
    result = explain(query, principal, retriever=service.retrieve)
    if (result["behavior"] != "answer" or result.get("metric") != code
            or not result.get("citations") or result.get("degraded")):
        raise PlanRejected("missing_or_degraded_evidence")
    for citation in result["citations"]:
        original = service.chunks.get(citation["chunk_id"])
        if (not original or original.get("metric") != code
                or citation.get("index_id") != service.data["index_id"]
                or citation.get("path") != "metrics/m1.yaml"
                or any(original.get(k) != citation.get(k) for k in ("path", "paragraph", "source_locator"))
                or not validate_source_citation(service.store.root, service.store.corpus, original)):
            raise PlanRejected("unverified_source")
    return result


def analyze(question, principal, warehouse, service, generate, *, slot=nullcontext):
    """One model call, two authorized definitions, one pinned warehouse read."""
    if getattr(warehouse, "storage", None) != "local":
        raise PlanRejected("local_only")
    versions = policy_version(), catalog_version()
    _check_question(question, principal)
    status = warehouse.status()
    prompt, expected = prepare(question, principal, status["data_as_of"])
    plan = expected if generate is None else validate(generate(prompt), expected)
    codes = plan["metrics"]

    def check_access():
        if (versions != (policy_version(), catalog_version())
                or not all(allowed_metric(principal, code) for code in codes)):
            raise PlanRejected("access_changed")

    check_access()
    index = service.data["index_id"]
    sources = [evidence(service, principal, code) for code in codes]
    if not index or any(source.get("index_id") != index for source in sources):
        raise PlanRejected("index_changed")
    check_access()
    registry = default_registry(comparison=True)
    parts = []
    params = {k: plan[k] for k in ("start", "end", "dimension")}
    with slot(), warehouse.read_snapshot() as snapshot:
        batch = snapshot.current_batch()
        if not batch or batch != status["batch_id"] or snapshot.status()["version"] != status["version"]:
            raise PlanRejected("snapshot_changed")
        with use_data_check_pipeline("pair"):
            for code, source in zip(codes, sources, strict=True):
                result = registry.execute(code, principal, snapshot, **params)
                if result["status"] in ("quality_failed", "missing_partition", "delayed"):
                    raise PlanRejected(result["status"])
                if result["status"] == "empty":
                    raise PlanRejected("empty_window")
                if (result["status"] != "ok" or result["metric"] != code
                        or result["snapshot"]["batch_id"] != batch or result["params"] != params):
                    raise PlanRejected("workflow_failed")
                part = dict(behavior="answer", metric=code, rows=result["rows"], plan=params,
                            published_batch=batch, definition=source["definition"], citations=source["citations"])
                if result.get("data_check"):
                    part["data_check"] = result["data_check"]
                if result.get("data_quality_warnings"):
                    part["data_quality_warnings"] = result["data_quality_warnings"]
                    part["warning_note"] = result.get("warning_note", "")
                parts.append(part)
    check_access()
    return dict(plan=plan, batch=batch, index_id=index, parts=parts, report=report(parts[1], parts[0]))
