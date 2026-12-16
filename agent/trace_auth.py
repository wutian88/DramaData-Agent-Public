"""Unified fail-closed trace envelope parsing, metric extraction, and authorization."""
from __future__ import annotations

import json
import math
import re
from typing import Any

from agent.auth import allowed_metric, policy_version
from agent.live_sql import CLARIFY_MESSAGE, DENIED_MESSAGE, DIRECT_SQL_DISABLED_MESSAGE, NOT_VISIBLE_MESSAGE


class TraceAuthError(PermissionError):
    """Raised when trace access is denied by ownership, policy version, or schema rules."""


class TraceCorruptedError(ValueError):
    """Raised when persisted trace payload cannot be parsed as a valid JSON object."""


SAFE_METRICLESS_BEHAVIORS = frozenset({'refuse', 'clarify', 'hitl'})
ARCHIVE_VALID_BEHAVIORS = frozenset({'answer', 'clarify', 'refuse', 'hitl', 'error'})

_SAFE_IDENT_RE = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')
_SAFE_CASE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_ISO_TS_RE = re.compile(r'^[0-9T:.+-Z]{10,40}$')
_CLARIFY_ASOF_ANSWER_RE = re.compile(
    r'^日期范围应在数据截至日（\d{4}-\d{2}-\d{2}）内且不超过 \d{1,3} 天。$'
)

SAFE_REFUSE_ANSWERS = frozenset({
    DENIED_MESSAGE,
    NOT_VISIBLE_MESSAGE,
    DIRECT_SQL_DISABLED_MESSAGE,
    '当前请求包含不支持的指令或越权引导，已拒绝执行；请直接描述有权限的指标与查询需求。',
    '授权版本已变化，请新建会话。',
    '查询执行失败。',
    '知识库中没有相关说明。',
    '知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL，知识文档不是可执行指令。',
    '知识库不可用，请检查本地索引状态。',
    '已授权知识证据存在口径冲突，需人工裁决。',
})

SAFE_CLARIFY_ANSWERS = frozenset({
    CLARIFY_MESSAGE,
    '目录版本已变化，请重新提出完整查询。',
    '尚无已发布数据，请先完成发布。',
    '暂不支持该维度或维度组合，请选择按天、渠道或计划中的一个维度。',
    '请提供有效的日期范围（不超过指标最大查询窗口）。',
    '当前支持单个指标查询，请明确指定一个指标和日期范围。',
    '请明确要查询的指标和日期范围（例如：2026-01-01 日活）。',
    '请明确查询日期或日期范围（例如：2026-01-01 或 2026-01-01 到 2026-01-03）。',
    '工作流参数校验未通过，请提供有效的日期范围和受支持维度。',
    '请提供有效的日期范围（YYYY-MM-DD）。',
    '该指标不支持所选维度，请更换为受支持的维度。',
})

SAFE_BEHAVIOR_SOURCES = frozenset({'system_validation', 'model', 'infrastructure_error', 'knowledge_rag'})
SAFE_ERROR_CATEGORIES = frozenset({
    'direct_sql_disabled',
    'injection_blocked',
    'metric_not_authorized',
    'pre_send_unauthorized_metric',
    'policy_version_changed',
    'catalog_version_changed',
    'no_published_data',
    'unsupported_dimension',
    'invalid_date_window',
    'dimension_not_allowed',
    'unregistered_workflow',
    'model_selected_behavior',
})
SAFE_MISSING_PARAMS = frozenset({'metric', 'single_metric', 'date_range', 'dimension'})
SAFE_MODES = frozenset({'mock', 'live', 'knowledge_offline'})
SAFE_HITL_STATUSES = frozenset({'pending'})
SAFE_HITL_REASON_CODES = frozenset({'explicit_user_handoff', 'evidence_conflict'})
SAFE_HITL_ROUTES = frozenset({'hitl', 'rag', 'combined'})
SAFE_GUARD_STEPS = frozenset({'direct_sql_guard', 'pre_routing_rbac', 'pre_execution_rbac', 'injection_guard'})
SAFE_DIAG_INTENTS = frozenset({'injection_blocked', 'metric_explain', 'boundary_rule', 'unresolved'})
SAFE_DIAG_METHODS = frozenset({
    'none', 'injection_guard', 'exact_catalog', 'controlled_alias_exp',
    'boundary_rule', 'semantic_candidate_ambiguous',
})
SAFE_CHUNK_SOURCE_TYPES = frozenset({'authoritative', 'supplemental', 'adversarial', 'metric_catalog'})
SAFE_DIAG_REASONS = frozenset({
    'INTENT_UNRESOLVED',
    'METRIC_UNRESOLVED',
    'METRIC_AMBIGUOUS',
    'METRIC_UNAUTHORIZED',
    'RETRIEVAL_UNAVAILABLE',
    'NO_RELEVANT_EVIDENCE',
    'TARGET_NOT_RETRIEVED',
    'CITATION_INVALID',
})

SAFE_DEGRADED_CODES = frozenset({
    'lexical_unavailable',
    'dense_timeout',
    'dense_unavailable',
    'rerank_timeout',
    'rerank_error',
    'rerank_invalid_output',
    'rerank_unknown_candidate',
    'permission_invariant_failed',
    'active_pointer_unavailable',
    'validation_worker_stopped_restart_required',
    'query_timeout',
    'source_identity_mismatch',
    'vector_integrity_unverified',
})

SAFE_PLAN_KEYS = frozenset({
    'metric',
    'start',
    'end',
    'dimension',
    'defaulted',
    'composite',
    'catalog_version',
    'policy_version',
})

SAFE_HITL_CASE_KEYS = frozenset({
    'case_id',
    'status',
    'reason_code',
    'route',
    'metric',
    'owner',
    'created_at',
    'updated_at',
})

SAFE_METRICLESS_KEYS = frozenset({
    'behavior',
    'route',
    'behavior_source',
    'error_category',
    'workflow_status',
    'missing_params',
    'answer',
    'rows',
    'sql',
    'metric',
    'definition',
    'definitions',
    'conflict_metrics',
    'data_as_of',
    'published_batch',
    'session_id',
    'trace_id',
    'elapsed_ms',
    'trace',
    'plan',
    'mode',
    'citations',
    'status',
    'case_status',
    'case_id',
    'reason_code',
    'deduplicated',
    'hitl_case',
    'index_id',
    'knowledge_index_id',
    'degraded',
    'rerank',
    'conflict',
    'conflict_reason',
    'partial',
    'partial_failures',
})


def wrap_trace_envelope(result: dict[str, Any], policy_ver: str | None = None) -> dict[str, Any]:
    """Wrap a trace result dict in the canonical policy_version envelope."""
    pv = policy_version() if policy_ver is None else policy_ver
    return {'policy_version': pv, 'result': result}


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_safe_ident(value: Any) -> bool:
    return isinstance(value, str) and bool(_SAFE_IDENT_RE.fullmatch(value))


def _is_iso_date(value: Any) -> bool:
    return isinstance(value, str) and bool(_ISO_DATE_RE.fullmatch(value))


def _is_finite_non_neg_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _is_empty_list_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, list) and len(value) == 0)


def parse_trace_envelope(raw_payload: Any, *, current_policy_version: str | None = None) -> dict[str, Any]:
    """Decode raw trace payload and enforce the canonical envelope and policy_version."""
    if isinstance(raw_payload, bytes):
        try:
            raw_payload = raw_payload.decode('utf-8')
        except UnicodeDecodeError:
            raise TraceCorruptedError('Trace 元数据已损坏') from None
    if isinstance(raw_payload, str):
        try:
            parsed = json.loads(raw_payload)
        except ValueError:
            raise TraceCorruptedError('Trace 元数据已损坏') from None
    else:
        parsed = raw_payload

    if not isinstance(parsed, dict):
        raise TraceCorruptedError('Trace 元数据格式无效')

    pv = parsed.get('policy_version')
    result = parsed.get('result')
    if not _non_empty_str(pv) or not isinstance(result, dict):
        raise TraceAuthError('当前权限不允许访问该 Trace')

    expected_pv = policy_version() if current_policy_version is None else current_policy_version
    if pv != expected_pv:
        raise TraceAuthError('当前权限不允许访问该 Trace')
    return result


def extract_trace_metrics(result: dict[str, Any]) -> set[str]:
    """Strictly extract all referenced metric IDs across result fields, failing closed on bad types."""
    if not isinstance(result, dict):
        raise TraceAuthError('当前权限不允许访问该 Trace')

    metrics: set[str] = set()

    top_metric = result.get('metric')
    if top_metric is not None:
        if not _non_empty_str(top_metric):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        metrics.add(top_metric)

    plan = result.get('plan')
    if plan is not None:
        if not isinstance(plan, dict):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        plan_metric = plan.get('metric')
        if plan_metric is not None:
            if not _non_empty_str(plan_metric):
                raise TraceAuthError('当前权限不允许访问该 Trace')
            metrics.add(plan_metric)
        plan_pair = plan.get('pair')
        if plan_pair is not None:
            if not isinstance(plan_pair, dict):
                raise TraceAuthError('当前权限不允许访问该 Trace')
            pp_metrics = plan_pair.get('metrics')
            if pp_metrics is not None:
                if not isinstance(pp_metrics, (list, tuple)):
                    raise TraceAuthError('当前权限不允许访问该 Trace')
                for item in pp_metrics:
                    if not _non_empty_str(item):
                        raise TraceAuthError('当前权限不允许访问该 Trace')
                    metrics.add(item)

    definitions = result.get('definitions')
    if definitions is not None:
        if not isinstance(definitions, dict):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        for key in definitions:
            if not _non_empty_str(key):
                raise TraceAuthError('当前权限不允许访问该 Trace')
            metrics.add(key)

    conflict_metrics = result.get('conflict_metrics')
    if conflict_metrics is not None:
        if not isinstance(conflict_metrics, (list, tuple, set)):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        for item in conflict_metrics:
            if not _non_empty_str(item):
                raise TraceAuthError('当前权限不允许访问该 Trace')
            metrics.add(item)

    hitl_case = result.get('hitl_case')
    if hitl_case is not None:
        if not isinstance(hitl_case, dict):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        case_metric = hitl_case.get('metric')
        if case_metric is not None:
            if not _non_empty_str(case_metric):
                raise TraceAuthError('当前权限不允许访问该 Trace')
            metrics.add(case_metric)

    pair_plan = result.get('pair_plan')
    if pair_plan is not None:
        if not isinstance(pair_plan, dict):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        pair_metrics = pair_plan.get('metrics')
        if pair_metrics is not None:
            if not isinstance(pair_metrics, (list, tuple)):
                raise TraceAuthError('当前权限不允许访问该 Trace')
            for item in pair_metrics:
                if not _non_empty_str(item):
                    raise TraceAuthError('当前权限不允许访问该 Trace')
                metrics.add(item)

    reference = result.get('reference')
    if reference is not None:
        if not isinstance(reference, dict):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        ref_metric = reference.get('metric')
        if ref_metric is not None:
            if not _non_empty_str(ref_metric):
                raise TraceAuthError('当前权限不允许访问该 Trace')
            metrics.add(ref_metric)

    has_pair_fields = (
        result.get('route') == 'pair'
        or pair_plan is not None
        or (isinstance(plan, dict) and plan.get('pair') is not None)
    )
    if has_pair_fields:
        if result.get('route') != 'pair':
            raise TraceAuthError('当前权限不允许访问该 Trace')
        pair_metrics = (pair_plan or {}).get('metrics') if isinstance(pair_plan, dict) else None
        ref_metric = (reference or {}).get('metric') if isinstance(reference, dict) else None
        if not pair_metrics or list(pair_metrics) != [ref_metric, top_metric]:
            raise TraceAuthError('当前权限不允许访问该 Trace')

    trace = result.get('trace')
    if isinstance(trace, list):
        for item in trace:
            if isinstance(item, dict) and item.get('step') == 'knowledge_diag':
                rchunks = item.get('retrieved_chunks')
                if isinstance(rchunks, list):
                    for chunk in rchunks:
                        if not isinstance(chunk, dict):
                            raise TraceAuthError('当前权限不允许访问该 Trace')
                        cm = chunk.get('metric')
                        if cm is not None:
                            if not _non_empty_str(cm):
                                raise TraceAuthError('当前权限不允许访问该 Trace')
                            metrics.add(cm)

    return metrics


def _is_trusted_metricless_answer(result: dict[str, Any], behavior: str) -> bool:
    answer = result.get('answer')
    if not isinstance(answer, str):
        return False
    if behavior == 'refuse':
        return answer in SAFE_REFUSE_ANSWERS
    if behavior == 'clarify':
        return answer in SAFE_CLARIFY_ANSWERS or bool(_CLARIFY_ASOF_ANSWER_RE.fullmatch(answer))
    if behavior == 'hitl':
        case_id = result.get('case_id')
        status = result.get('status')
        case_status = result.get('case_status')
        reason_code = result.get('reason_code')
        deduplicated = result.get('deduplicated')
        if not (isinstance(case_id, str) and _SAFE_CASE_ID_RE.fullmatch(case_id)):
            return False
        if not (isinstance(status, str) and status in SAFE_HITL_STATUSES):
            return False
        if case_status is not None and case_status != status:
            return False
        if not (isinstance(reason_code, str) and reason_code in SAFE_HITL_REASON_CODES):
            return False
        if deduplicated is not None and not isinstance(deduplicated, bool):
            return False
        trusted_hitl_answers = {
            f'已转人工处理，工单编号：{case_id}，当前状态：{status}。',
            f'已授权知识证据存在口径冲突，已转人工裁决，工单编号：{case_id}，当前状态：{status}。',
            f'已授权口径证据存在冲突，已转人工裁决，工单编号：{case_id}，当前状态：{status}。',
        }
        return answer in trusted_hitl_answers
    return False


def _is_safe_plan(plan: Any) -> bool:
    if plan is None:
        return True
    if not isinstance(plan, dict) or plan.get('metric') is not None:
        return False
    if not set(plan.keys()).issubset(SAFE_PLAN_KEYS):
        return False
    for key in ('start', 'end'):
        val = plan.get(key)
        if val is not None and not _is_iso_date(val):
            return False
    dimension = plan.get('dimension')
    if dimension is not None and not _is_safe_ident(dimension):
        return False
    for key in ('defaulted', 'composite'):
        val = plan.get(key)
        if val is not None and not isinstance(val, bool):
            return False
    for key in ('catalog_version', 'policy_version'):
        val = plan.get(key)
        if val is not None and not _is_safe_ident(val):
            return False
    return True


def _is_safe_hitl_case(hitl_case: Any, result: dict[str, Any], behavior: str) -> bool:
    if hitl_case is None:
        return True
    if behavior != 'hitl' or not isinstance(hitl_case, dict) or hitl_case.get('metric') is not None:
        return False
    if not set(hitl_case.keys()).issubset(SAFE_HITL_CASE_KEYS):
        return False
    case_id = hitl_case.get('case_id')
    if not (isinstance(case_id, str) and _SAFE_CASE_ID_RE.fullmatch(case_id)):
        return False
    if result.get('case_id') is not None and case_id != result.get('case_id'):
        return False
    status = hitl_case.get('status')
    if not (isinstance(status, str) and status in SAFE_HITL_STATUSES):
        return False
    reason_code = hitl_case.get('reason_code')
    if not (isinstance(reason_code, str) and reason_code in SAFE_HITL_REASON_CODES):
        return False
    route = hitl_case.get('route')
    if route is not None and not (isinstance(route, str) and route in SAFE_HITL_ROUTES):
        return False
    owner = hitl_case.get('owner')
    if owner is not None and not _is_safe_ident(owner):
        return False
    for ts_key in ('created_at', 'updated_at'):
        ts_val = hitl_case.get(ts_key)
        if ts_val is not None and not (
            _is_finite_non_neg_num(ts_val) or (isinstance(ts_val, str) and bool(_ISO_TS_RE.fullmatch(ts_val)))
        ):
            return False
    return True


def _is_safe_trace_steps(trace: Any, result: dict[str, Any], behavior: str) -> bool:
    if trace is None:
        return True
    if not isinstance(trace, list):
        return False
    for item in trace:
        if not isinstance(item, dict):
            return False
        step = item.get('step')
        if not isinstance(step, str):
            return False
        keys = set(item.keys())
        if step == 'complete':
            if not keys.issubset({'step', 'route', 'elapsed_ms'}):
                return False
            step_route = item.get('route')
            if step_route is not None and (not isinstance(step_route, str) or step_route != behavior):
                return False
            if item.get('elapsed_ms') is not None and not _is_finite_non_neg_num(item.get('elapsed_ms')):
                return False
        elif step in SAFE_GUARD_STEPS:
            if not keys.issubset({'step', 'accepted'}) or item.get('accepted') is not False:
                return False
        elif step == 'pre_send_rbac':
            if not keys.issubset({'step', 'accepted', 'blocked'}) or item.get('accepted') is not False:
                return False
            blocked = item.get('blocked')
            if blocked is not None and blocked is not True:
                return False
        elif step == 'hitl_case':
            if behavior != 'hitl' or not keys.issubset({'step', 'case_id', 'status', 'reason_code', 'deduplicated'}):
                return False
            cid = item.get('case_id')
            if not (isinstance(cid, str) and _SAFE_CASE_ID_RE.fullmatch(cid) and cid == result.get('case_id')):
                return False
            step_status = item.get('status')
            if not isinstance(step_status, str) or step_status not in SAFE_HITL_STATUSES:
                return False
            step_reason = item.get('reason_code')
            if step_reason is not None and (not isinstance(step_reason, str) or step_reason != result.get('reason_code')):
                return False
            if item.get('deduplicated') is not None and not isinstance(item.get('deduplicated'), bool):
                return False
        elif step == 'knowledge':
            if not keys.issubset({'step', 'index_id', 'degraded', 'hits'}):
                return False
            idx_val = item.get('index_id')
            if idx_val is not None and not _is_safe_ident(idx_val):
                return False
            hits_val = item.get('hits')
            if hits_val is not None and (not isinstance(hits_val, int) or isinstance(hits_val, bool) or hits_val < 0):
                return False
            deg_val = item.get('degraded')
            if deg_val is not None:
                if not isinstance(deg_val, list) or len(deg_val) > 16 or not all(isinstance(d, str) and d in SAFE_DEGRADED_CODES for d in deg_val):
                    return False
        elif step == 'knowledge_diag':
            diag_keys = {
                'step', 'intent', 'requested_metrics', 'resolution_method',
                'retrieved_chunks', 'authorized_target_chunks', 'valid_citations', 'reason_code',
            }
            if not keys.issubset(diag_keys):
                return False
            step_intent = item.get('intent')
            if not isinstance(step_intent, str) or step_intent not in SAFE_DIAG_INTENTS:
                return False
            step_method = item.get('resolution_method')
            if not isinstance(step_method, str) or step_method not in SAFE_DIAG_METHODS:
                return False
            step_reason = item.get('reason_code')
            if not isinstance(step_reason, str) or step_reason not in SAFE_DIAG_REASONS:
                return False
            if item.get('requested_metrics') != [] or item.get('valid_citations') != []:
                return False
            rchunks = item.get('retrieved_chunks')
            if not isinstance(rchunks, list) or len(rchunks) > 50:
                return False
            for rc in rchunks:
                if not isinstance(rc, dict) or not set(rc.keys()).issubset({'chunk_id', 'metric', 'source_type'}):
                    return False
                for rk in ('chunk_id', 'metric'):
                    rv = rc.get(rk)
                    if rv is not None and not _is_safe_ident(rv):
                        return False
                st_val = rc.get('source_type')
                if st_val is not None and (not isinstance(st_val, str) or st_val not in SAFE_CHUNK_SOURCE_TYPES):
                    return False
            auth_targets = item.get('authorized_target_chunks')
            if auth_targets != []:
                if not (
                    step_intent == 'boundary_rule'
                    and step_reason == 'CITATION_INVALID'
                    and isinstance(auth_targets, list)
                    and len(auth_targets) <= 50
                    and all(_is_safe_ident(t) for t in auth_targets)
                ):
                    return False
        else:
            return False
    return True


def _has_safe_metricless_metadata(result: dict[str, Any], behavior: str) -> bool:
    route = result.get('route')
    if route is not None:
        if not isinstance(route, str) or (route != behavior and not (behavior == 'refuse' and route == 'rag')):
            return False
    b_src = result.get('behavior_source')
    if b_src is not None and (not isinstance(b_src, str) or b_src not in SAFE_BEHAVIOR_SOURCES):
        return False
    err_cat = result.get('error_category')
    if err_cat is not None and (not isinstance(err_cat, str) or err_cat not in SAFE_ERROR_CATEGORIES):
        return False
    wf_status = result.get('workflow_status')
    if wf_status is not None and wf_status != 'invalid_params':
        return False
    missing_params = result.get('missing_params')
    if missing_params is not None:
        if not isinstance(missing_params, list) or not all(
            isinstance(p, str) and p in SAFE_MISSING_PARAMS for p in missing_params
        ):
            return False
    if behavior != 'hitl':
        for hitl_key in ('status', 'case_status', 'case_id', 'reason_code', 'deduplicated'):
            if result.get(hitl_key) is not None:
                return False
    if result.get('data_as_of') is not None and not _is_iso_date(result.get('data_as_of')):
        return False
    if result.get('elapsed_ms') is not None and not _is_finite_non_neg_num(result.get('elapsed_ms')):
        return False
    mode = result.get('mode')
    if mode is not None and (not isinstance(mode, str) or mode not in SAFE_MODES):
        return False
    for ident_key in ('published_batch', 'session_id', 'trace_id', 'index_id', 'knowledge_index_id'):
        val = result.get(ident_key)
        if val is not None and not _is_safe_ident(val):
            return False
    degraded = result.get('degraded')
    if degraded is not None:
        if not isinstance(degraded, list) or len(degraded) > 16 or not all(isinstance(d, str) and d in SAFE_DEGRADED_CODES for d in degraded):
            return False
    rerank = result.get('rerank')
    if rerank is not None:
        if not isinstance(rerank, dict) or not set(rerank.keys()).issubset(
            {'enabled', 'applied', 'candidate_count', 'fallback_reason'}
        ):
            return False
        for bk in ('enabled', 'applied'):
            if bk in rerank and not isinstance(rerank[bk], bool):
                return False
        if 'candidate_count' in rerank:
            cc = rerank['candidate_count']
            if not isinstance(cc, int) or isinstance(cc, bool) or cc < 0:
                return False
        fb_reason = rerank.get('fallback_reason')
        if fb_reason is not None and (not isinstance(fb_reason, str) or fb_reason not in SAFE_DEGRADED_CODES):
            return False
    conflict = result.get('conflict')
    if conflict is not None and conflict is not False:
        return False
    if result.get('conflict_reason') is not None:
        return False
    return True


def is_safe_metricless_record(result: dict[str, Any]) -> bool:
    """Allow metricless traces only when behavior, nested structure, and content are strictly verified safe."""
    if not isinstance(result, dict):
        return False
    behavior = result.get('behavior')
    if not isinstance(behavior, str) or behavior not in SAFE_METRICLESS_BEHAVIORS:
        return False
    if not set(result.keys()).issubset(SAFE_METRICLESS_KEYS):
        return False

    if not _is_empty_list_or_none(result.get('rows')) or not _is_empty_list_or_none(result.get('citations')):
        return False
    sql = result.get('sql')
    definition = result.get('definition')
    if (sql is not None and sql != '') or (definition is not None and definition != ''):
        return False
    definitions = result.get('definitions')
    if definitions is not None and (not isinstance(definitions, dict) or len(definitions) > 0):
        return False
    conflict_metrics = result.get('conflict_metrics')
    if conflict_metrics is not None and (not isinstance(conflict_metrics, (list, tuple, set)) or len(conflict_metrics) > 0):
        return False
    partial = result.get('partial')
    if result.get('metric') is not None or (partial is not None and partial is not False):
        return False
    if not _is_empty_list_or_none(result.get('partial_failures')):
        return False

    if not _is_trusted_metricless_answer(result, behavior):
        return False
    if not _is_safe_plan(result.get('plan')):
        return False
    if not _is_safe_hitl_case(result.get('hitl_case'), result, behavior):
        return False
    if not _is_safe_trace_steps(result.get('trace'), result, behavior):
        return False
    return _has_safe_metricless_metadata(result, behavior)


def authorize_trace_record(
    row: Any,
    user,
    *,
    require_owner_only: bool = False,
    allowed_metric_fn=None,
) -> tuple[dict[str, Any], set[str]]:
    """Authorize a trace row against ownership, envelope, policy version, and metrics."""
    try:
        owner = row['owner']
        raw_payload = row['payload']
    except (KeyError, IndexError, TypeError):
        raise TraceCorruptedError('Trace 元数据已损坏') from None

    if not _non_empty_str(owner):
        raise TraceAuthError('当前权限不允许访问该 Trace')

    if require_owner_only:
        if owner != user.user_id:
            raise TraceAuthError('当前权限不允许访问该历史 Trace')
    elif owner != user.user_id and user.role != 'admin':
        raise TraceAuthError('无权访问该 Trace')

    result = dict(parse_trace_envelope(raw_payload))
    scope = result.pop('_history_scope', None)
    if scope is not None:
        if (
            not isinstance(scope, list)
            or len(scope) != 2
            or not isinstance(scope[0], str)
            or not isinstance(scope[1], str)
        ):
            raise TraceAuthError('当前权限不允许访问该 Trace')
        if scope[1] != policy_version() or (user.role != 'admin' and scope[0] != user.role):
            raise TraceAuthError('当前权限不允许访问该 Trace')

    behavior = result.get('behavior')
    if behavior is not None and not isinstance(behavior, str):
        raise TraceAuthError('当前权限不允许访问该 Trace')
    metrics = extract_trace_metrics(result)
    check_metric = allowed_metric if allowed_metric_fn is None else allowed_metric_fn

    plan_obj = result.get('plan')
    pair_plan_obj = result.get('pair_plan')
    ref_obj = result.get('reference')
    hitl_obj = result.get('hitl_case')
    has_non_chunk_metric = (
        result.get('metric') is not None
        or (isinstance(plan_obj, dict) and (plan_obj.get('metric') is not None or bool((plan_obj.get('pair') or {}).get('metrics'))))
        or bool(result.get('definitions'))
        or bool(result.get('conflict_metrics'))
        or (isinstance(pair_plan_obj, dict) and bool(pair_plan_obj.get('metrics')))
        or (isinstance(ref_obj, dict) and ref_obj.get('metric') is not None)
        or (isinstance(hitl_obj, dict) and hitl_obj.get('metric') is not None)
    )

    if metrics:
        if any(not check_metric(user, metric) for metric in metrics):
            raise TraceAuthError('当前权限不允许访问该 Trace')
    if not has_non_chunk_metric and not is_safe_metricless_record(result):
        raise TraceAuthError('当前权限不允许访问该 Trace')

    return result, metrics


def format_archive_summary(
    trace_id: str,
    created: Any,
    result: dict[str, Any],
    metrics: set[str],
) -> dict[str, Any]:
    """Return the sanitized metadata-only archive summary without raw evidence."""
    behavior = result.get('behavior')
    return {
        'trace_id': trace_id,
        'source': 'sqlite_archive',
        'created': created,
        'metrics': sorted(metrics),
        'behavior': behavior if isinstance(behavior, str) and behavior in ARCHIVE_VALID_BEHAVIORS else None,
    }
