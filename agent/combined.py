"""Build response fields after authorization and conflict handling. No I/O."""
from __future__ import annotations

import json


def combined_fields(wf: dict, rag: dict, *, metric: str, asof, plan: dict) -> dict:
    wf_ok = wf.get('status') in ('ok', 'empty')
    definition = (rag.get('definitions') or {}).get(metric)
    if not definition and rag.get('metric') == metric:
        definition = rag.get('definition')
    rag_ok = rag.get('behavior') == 'answer' and bool(definition)
    snapshot = wf.get('snapshot') or {}
    index = rag.get('index_id')
    fields = dict(
        route='combined', metric=metric, plan=plan, snapshot=snapshot,
        knowledge_index_id=index, workflow_status=wf.get('status'),
        rag_status='ok' if rag_ok else 'failed', partial=wf_ok != rag_ok,
        partial_failures=[name for name, ok in (('workflow', wf_ok), ('rag', rag_ok)) if not ok],
    )
    if not wf_ok and not rag_ok:
        return dict(
            fields, behavior='error',
            error_category=wf.get('error_category') or 'combined_failed',
            answer='数据查询与口径检索均未完成，请检查系统状态或受权 trace。',
        )

    date = snapshot.get('data_as_of') or asof
    fields.update(
        behavior='answer', data_as_of=date,
        rows=wf.get('rows', []) if wf_ok else [], sql=wf.get('sql') if wf_ok else None,
        definition=definition if rag_ok else '', citations=rag.get('citations', []) if rag_ok else [],
        rerank=rag.get('rerank'), degraded=rag.get('degraded', []),
    )
    if not wf_ok:
        reason = wf.get('error_category') or wf.get('status')
        fields['answer'] = f"指标口径：{definition}。知识索引：{index}；数据查询部分失败（{reason}）。"
        return fields

    data = (
        f"结果：{json.dumps(fields['rows'], ensure_ascii=False)}"
        if wf['status'] == 'ok' else '指定条件下暂无数据'
    )
    source = f"数据快照：{snapshot.get('version')}（截至 {date}）"
    if rag_ok:
        fields.update(
            result_type=wf.get('result_type'), dimension_semantics=wf.get('dimension_semantics'),
            answer=f"{data}。指标口径：{definition}。{source}；知识索引：{index}。",
        )
    else:
        fields['answer'] = f"{data}。{source}；口径说明部分失败（知识检索未返回可用结果）。"
    return fields
