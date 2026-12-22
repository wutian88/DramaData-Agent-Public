"""Route handlers. Authorization and intent selection stay in router."""
from __future__ import annotations

import json

from fastapi import HTTPException

from agent.auth import allowed_metric
from agent.engine import _json
from agent.knowledge.answer import explain
from agent.live_sql import DENIED_MESSAGE


def run_workflow(registry, metric: str, principal, warehouse, plan: dict, acquire_capacity, release_capacity) -> tuple[dict, str | None]:
    acquired = False
    if acquire_capacity is not None:
        acquired = acquire_capacity()
        if not acquired:
            raise HTTPException(429, '并发名额已满')
    try:
        with warehouse.read_snapshot() as snapshot:
            batch = snapshot.current_batch()
            wf = registry.execute(
                metric,
                principal,
                snapshot,
                start=plan['start'],
                end=plan['end'],
                dimension=plan['dimension'],
            )
            return wf, batch
    except HTTPException:
        raise
    except Exception as exc:
        snap = warehouse.status() if warehouse is not None else {}
        return (
            {
                'workflow': f'{metric}_query',
                'metric': metric,
                'status': 'execution_error',
                'error_category': 'execution_error',
                'rows': [],
                'sql': None,
                'snapshot': {
                    'version': snap.get('version'),
                    'batch_id': snap.get('batch_id'),
                    'data_as_of': snap.get('data_as_of'),
                    'storage': snap.get('storage'),
                },
                'params': {'start': plan.get('start'), 'end': plan.get('end'), 'dimension': plan.get('dimension')},
                'trace': [{'step': 'workflow_error', 'error': type(exc).__name__}],
            },
            snap.get('batch_id'),
        )
    finally:
        if acquired and release_capacity is not None:
            release_capacity()


def create_handoff(
    *, principal, hitl_store, hitl_accepting, idempotency_key, trace, base_result,
    current_batch, reason_code: str, source_route: str, metric: str | None, answer: str, extra: dict | None = None) -> tuple[dict, str | None]:
    if not hitl_accepting:
        return base_result(behavior='error', route='hitl',
                           error_category='hitl_paused',
                           answer='人工工单暂缓受理。'), current_batch
    if hitl_store is None:
        raise RuntimeError('HITL store is not configured')
    safe_metric = metric if (metric and allowed_metric(principal, metric)) else None
    from agent.observability import record_state_write
    backend = 'sqlite' if type(hitl_store).__name__ == 'HITLStore' else 'postgres'
    try:
        case, deduplicated = hitl_store.create_or_get(
            principal,
            idempotency_key=idempotency_key,
            reason_code=reason_code,
            route=source_route,
            metric=safe_metric,
        )
    except Exception:
        record_state_write(backend, 'hitl_case', 'error')
        raise
    record_state_write(backend, 'hitl_case', 'ok')
    trace.append({'step': 'hitl_case', 'case_id': case['case_id'], 'status': case['status'], 'reason_code': reason_code, 'deduplicated': deduplicated})
    fields = {
        'behavior': 'hitl',
        'route': 'hitl',
        'status': case['status'],
        'case_status': case['status'],
        'case_id': case['case_id'],
        'reason_code': case['reason_code'],
        'deduplicated': deduplicated,
        'metric': safe_metric,
        'answer': answer.format(case_id=case['case_id'], status=case['status']),
    }
    if extra:
        fields.update(extra)
    return base_result(**fields), current_batch


def knowledge_answer(question, principal, *, knowledge_retriever, trace, escalate_hitl, asof, current_batch):
    rag = explain(question, principal, retriever=knowledge_retriever)
    trace.extend(rag.get('trace', []))
    if rag.get('conflict'):
        return escalate_hitl(
            reason_code='evidence_conflict',
            source_route='rag',
            metric=rag.get('metric'),
            answer='已授权知识证据存在口径冲突，已转人工裁决，工单编号：{case_id}，当前状态：{status}。',
            extra={
                'knowledge_index_id': rag.get('index_id'),
                'citations': rag.get('citations', []),
                'conflict': True,
                'conflict_reason': rag.get('conflict_reason'),
                'conflict_metrics': rag.get('conflict_metrics', []),
                'degraded': rag.get('degraded', []),
                'rerank': rag.get('rerank'),
            },
        )
    rag_out = dict(rag)
    rag_out.update(
        route='rag',
        behavior_source='knowledge_rag',
        knowledge_index_id=rag.get('index_id'),
        data_as_of=asof,
    )
    return _json(rag_out), current_batch


def workflow_answer(wf, batch, *, metric, asof, plan_with_versions, base_result):
    wf_status = wf['status']
    if wf_status == 'unauthorized':
        return base_result(behavior='refuse', route='refuse', error_category='metric_not_authorized', answer=DENIED_MESSAGE), batch
    if wf_status == 'invalid_params':
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                workflow_status='invalid_params',
                error_category=wf.get('error_category'),
                metric=metric,
                snapshot=wf.get('snapshot'),
                plan=plan_with_versions,
                answer='工作流参数校验未通过，请提供有效的日期范围和受支持维度。',
            ),
            batch,
        )
    if wf_status == 'quality_failed':
        return (
            base_result(
                behavior='error',
                route='workflow',
                workflow_status='quality_failed',
                error_category='quality_failed',
                metric=metric,
                snapshot=wf.get('snapshot'),
                plan=plan_with_versions,
                answer=wf.get('message') or '数据质量校验未通过，暂无法提供该指标结果，请联系管理员核查发布批次。',
            ),
            batch,
        )
    if wf_status in ('missing_partition', 'delayed'):
        return (
            base_result(
                behavior='clarify',
                route='clarify',
                workflow_status=wf_status,
                error_category=wf_status,
                metric=metric,
                snapshot=wf.get('snapshot'),
                plan=plan_with_versions,
                answer=wf.get('message') or '数据分区或新鲜度未满足查询要求，请调整日期范围或稍后重试。',
            ),
            batch,
        )
    if wf_status == 'execution_error':
        return (
            base_result(
                behavior='error',
                route='workflow',
                workflow_status='execution_error',
                error_category=wf.get('error_category') or 'execution_error',
                metric=metric,
                snapshot=wf.get('snapshot'),
                plan=plan_with_versions,
                answer='工作流查询执行失败，请检查数据快照或受权 trace。',
            ),
            batch,
        )
    if wf_status == 'empty':
        snap_ver = (wf.get('snapshot') or {}).get('version')
        snap_asof = (wf.get('snapshot') or {}).get('data_as_of') or asof
        return (
            base_result(
                behavior='answer',
                route='workflow',
                workflow_status='empty',
                metric=metric,
                rows=[],
                sql=wf.get('sql'),
                snapshot=wf.get('snapshot'),
                data_as_of=snap_asof,
                result_type=wf.get('result_type'),
                dimension_semantics=wf.get('dimension_semantics'),
                plan=plan_with_versions,
                answer=f'工作流执行完成，指定条件下暂无数据。快照版本：{snap_ver}，数据截至 {snap_asof}。',
            ),
            batch,
        )
    snap_ver = (wf.get('snapshot') or {}).get('version')
    snap_asof = (wf.get('snapshot') or {}).get('data_as_of') or asof
    return (
        base_result(
            behavior='answer',
            route='workflow',
            workflow_status='ok',
            metric=metric,
            rows=wf.get('rows', []),
            sql=wf.get('sql'),
            snapshot=wf.get('snapshot'),
            data_as_of=snap_asof,
            result_type=wf.get('result_type'),
            dimension_semantics=wf.get('dimension_semantics'),
            data_check=wf.get('data_check'),
            data_quality_warnings=wf.get('data_quality_warnings'),
            plan=plan_with_versions,
            answer=f"结果：{json.dumps(wf.get('rows', []), ensure_ascii=False)}。快照版本：{snap_ver}，数据截至 {snap_asof}。{wf.get('warning_note', '')}",
        ),
        batch,
    )
