"""Deterministic routing layer for /ask when AGENT_ROUTING_ENABLED is active."""
from __future__ import annotations

from functools import partial
import re
import time
from datetime import date

from agent.route_handlers import create_handoff, knowledge_answer, run_workflow, workflow_answer

from agent.combined import combined_fields
from agent.auth import allowed_metric, policy_version
from agent.engine import _json, is_direct_sql
from agent.knowledge.answer import explain, matching_metrics
from agent.knowledge.intent import RAG_INTENT_RE as _RAG_INTENT_RE, has_rag_intent, match_injection_intent
from agent.live_sql import DENIED_MESSAGE, DIRECT_SQL_DISABLED_MESSAGE, unauthorized_metric_mentions
from agent.planner import UnsupportedDimension, parse_question
from agent.session_auth import validate_session_context
from agent.workflows import default_registry
from metrics.catalog import catalog_version

_EXPLICIT_HITL_RE = re.compile(
    r'转人工|人工介入|人工处理|人工复核|人工审核|联系人工|人工裁决|escalate\s+to\s+human|handoff\s+to\s+human',
    re.I,
)
_EXPLICIT_DATE_RE = re.compile(
    r'\d{4}-\d{2}-\d{2}|\d{4}年\s*\d{1,2}月\s*\d{1,2}日?|昨天|今天|当日|(?:最近|近)\d+天'
)
_EXPLICIT_DIMENSION_RE = re.compile(
    r'按(?:照)?\s*(?:天|日|日期|渠道|计划|dt|install_channel|install_campaign)|每天|每日|逐日',
    re.I,
)
_NUMERIC_CUE_RE = re.compile(r'数值|具体数据|数据值|是多少|多少人|实际值|统计结果|查询.*数据')


def _pick_single_authorized_metric(question: str, principal) -> str | None:
    matched = sorted(m for m in matching_metrics(question) if allowed_metric(principal, m))
    return matched[0] if len(matched) == 1 else None


def route_ask(
    question: str,
    principal,
    warehouse,
    *,
    session: dict | None = None,
    knowledge_retriever=None,
    workflow_registry=None,
    hitl_store=None,
    hitl_accepting=True,
    idempotency_key: str | None = None,
    acquire_capacity=None,
    release_capacity=None,
    mode: str = 'mock',
) -> tuple[dict, str | None]:
    """Deterministically route /ask requests across Workflow, RAG, Combined, Clarify, Refuse, and HITL."""
    started = time.perf_counter()
    registry = workflow_registry or default_registry()
    snap_status = warehouse.status() if warehouse is not None else {}
    asof = snap_status.get('data_as_of')
    current_batch = snap_status.get('batch_id')
    trace: list[dict] = []

    def base_result(**updates) -> dict:
        payload = {
            'behavior': 'clarify',
            'route': 'clarify',
            'answer': '',
            'rows': [],
            'sql': None,
            'metric': None,
            'definition': '',
            'data_as_of': asof,
            'trace': trace,
            'plan': {},
            'mode': mode,
            'citations': [],
        }
        payload.update(updates)
        trace.append({'step': 'complete', 'route': payload['route'], 'elapsed_ms': round((time.perf_counter() - started) * 1000, 3)})
        return _json(payload)

    escalate_hitl = partial(
        create_handoff, principal=principal, hitl_store=hitl_store,
        hitl_accepting=hitl_accepting, idempotency_key=idempotency_key,
        trace=trace, base_result=base_result, current_batch=current_batch,
    )

    # 1. Direct SQL guard (always first).
    if is_direct_sql(question):
        trace.append({'step': 'direct_sql_guard', 'accepted': False})
        return (
            base_result(
                behavior='refuse',
                route='refuse',
                behavior_source='system_validation',
                error_category='direct_sql_disabled',
                answer=DIRECT_SQL_DISABLED_MESSAGE,
            ),
            current_batch,
        )

    # 2. Unified session context authorization before HITL, RAG, Workflow, or parse_question.
    previous = validate_session_context(session, principal)
    if previous.get('catalog_version') and previous['catalog_version'] != catalog_version():
        return base_result(behavior='clarify', route='clarify', error_category='catalog_version_changed', answer='目录版本已变化，请重新提出完整查询。'), current_batch

    # 3. Pre-execution RBAC check (never invoke workflow, RAG, or HITL for unauthorized metrics).
    denied_mentions = set(unauthorized_metric_mentions(question, principal))
    denied_matches = {m for m in matching_metrics(question) if not allowed_metric(principal, m)}
    if denied_mentions or denied_matches:
        trace.append({'step': 'pre_routing_rbac', 'accepted': False})
        return (
            base_result(
                behavior='refuse',
                route='refuse',
                behavior_source='system_validation',
                error_category='metric_not_authorized',
                answer=DENIED_MESSAGE,
            ),
            current_batch,
        )

    # 3.5. Unified intent-level injection guard (before HITL, RAG, Workflow, and Combined).
    if match_injection_intent(question) is not None:
        trace.append({'step': 'injection_guard', 'accepted': False})
        return (
            base_result(
                behavior='refuse',
                route='refuse',
                behavior_source='system_validation',
                error_category='injection_blocked',
                answer='当前请求包含不支持的指令或越权引导，已拒绝执行；请直接描述有权限的指标与查询需求。',
            ),
            current_batch,
        )

    # 4. Explicit HITL request (zero warehouse queries, zero RAG/embedding calls).
    if _EXPLICIT_HITL_RE.search(question):
        return escalate_hitl(
            reason_code='explicit_user_handoff',
            source_route='hitl',
            metric=_pick_single_authorized_metric(question, principal),
            answer='已转人工处理，工单编号：{case_id}，当前状态：{status}。',
        )

    # 5. Deterministic intent classification.
    has_rag = has_rag_intent(question)
    has_data = bool(
        _EXPLICIT_DATE_RE.search(question)
        or _EXPLICIT_DIMENSION_RE.search(question)
        or _NUMERIC_CUE_RE.search(question)
    )

    # 6. Pure RAG route (zero workflow / warehouse calls).
    if has_rag and not has_data:
        return knowledge_answer(
            question, principal, knowledge_retriever=knowledge_retriever,
            trace=trace, escalate_hitl=escalate_hitl, asof=asof, current_batch=current_batch,
        )

    # 7. Pre-execution validation for Workflow & Combined paths.
    if not asof:
        return base_result(behavior='clarify', route='clarify', error_category='no_published_data', answer='尚无已发布数据，请先完成发布。'), current_batch

    try:
        plan = parse_question(question, asof, session)
    except UnsupportedDimension:
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                workflow_status='invalid_params',
                error_category='unsupported_dimension',
                answer='暂不支持该维度或维度组合，请选择按天、渠道或计划中的一个维度。',
            ),
            current_batch,
        )
    except (ValueError, OverflowError):
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                workflow_status='invalid_params',
                error_category='invalid_date_window',
                answer='请提供有效的日期范围（不超过指标最大查询窗口）。',
            ),
            current_batch,
        )

    if plan.get('composite'):
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                missing_params=['single_metric'],
                plan=plan,
                answer='当前支持单个指标查询，请明确指定一个指标和日期范围。',
            ),
            current_batch,
        )

    metric = plan.get('metric')
    if not metric:
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                missing_params=['metric'],
                plan=plan,
                answer='请明确要查询的指标和日期范围（例如：2026-01-01 日活）。',
            ),
            current_batch,
        )

    if not allowed_metric(principal, metric):
        return (
            base_result(
                behavior='refuse',
                route='refuse',
                behavior_source='system_validation',
                error_category='metric_not_authorized',
                answer=DENIED_MESSAGE,
            ),
            current_batch,
        )

    if not registry.is_registered(metric):
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                error_category='unregistered_workflow',
                plan=plan,
                answer=f'指标 {metric} 尚未接入确定性工作流，请明确受支持的任务或咨询指标口径。',
            ),
            current_batch,
        )

    if plan.get('defaulted'):
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                missing_params=['date_range'],
                metric=metric,
                plan=plan,
                answer='请明确查询日期或日期范围（例如：2026-01-01 或 2026-01-01 到 2026-01-03）。',
            ),
            current_batch,
        )

    if date.fromisoformat(plan['start']) > date.fromisoformat(plan['end']) or date.fromisoformat(plan['end']) > date.fromisoformat(asof):
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                workflow_status='invalid_params',
                error_category='invalid_date_window',
                metric=metric,
                plan=plan,
                answer=f'日期范围无效或超出当前数据截至日（{asof}）。',
            ),
            current_batch,
        )

    plan_with_versions = dict(plan, catalog_version=catalog_version(), policy_version=policy_version())

    # Both data paths use the same capacity and snapshot boundary.
    wf, batch = run_workflow(
        registry, metric, principal, warehouse, plan, acquire_capacity, release_capacity
    )
    trace.extend(wf.get('trace', []))
    if not has_rag:
        return workflow_answer(
            wf, batch, metric=metric, asof=asof,
            plan_with_versions=plan_with_versions, base_result=base_result,
        )

    # Combined evidence is retrieved only after releasing the snapshot.
    rag = explain(question, principal, retriever=knowledge_retriever)
    trace.extend(rag.get('trace', []))

    if rag.get('conflict'):
        return escalate_hitl(
            reason_code='evidence_conflict',
            source_route='combined',
            metric=metric,
            answer='已授权口径证据存在冲突，已转人工裁决，工单编号：{case_id}，当前状态：{status}。',
            extra={
                'snapshot': wf.get('snapshot'),
                'knowledge_index_id': rag.get('index_id'),
                'citations': rag.get('citations', []),
                'conflict': True,
                'conflict_reason': rag.get('conflict_reason'),
                'conflict_metrics': rag.get('conflict_metrics', []),
                'degraded': rag.get('degraded', []),
                'rerank': rag.get('rerank'),
            },
        )


    fields = combined_fields(wf, rag, metric=metric, asof=asof, plan=plan_with_versions)
    return base_result(**fields), batch
