"""Template-only explanations. Retrieved prose can never issue instructions."""
import inspect
import json
import re
import unicodedata
from agent.auth import allowed_metric
from metrics.catalog import catalog
from .aliases_exp import resolve_experimental_aliases
from .intent import has_rag_intent, match_injection_intent
from .lineage import (
    TABLE_BUSINESS_NAMES,
    _extract_referenced_columns,
    render_lineage_business_desc,
)

TRACE_STEP_KNOWLEDGE_DIAG = 'knowledge_diag'

REASON_INTENT_UNRESOLVED = 'INTENT_UNRESOLVED'
REASON_METRIC_UNRESOLVED = 'METRIC_UNRESOLVED'
REASON_METRIC_AMBIGUOUS = 'METRIC_AMBIGUOUS'
REASON_METRIC_UNAUTHORIZED = 'METRIC_UNAUTHORIZED'
REASON_RETRIEVAL_UNAVAILABLE = 'RETRIEVAL_UNAVAILABLE'
REASON_NO_RELEVANT_EVIDENCE = 'NO_RELEVANT_EVIDENCE'
REASON_TARGET_NOT_RETRIEVED = 'TARGET_NOT_RETRIEVED'
REASON_FACTS_MISSING = 'FACTS_MISSING'
REASON_CITATION_INVALID = 'CITATION_INVALID'
REASON_EVIDENCE_CONFLICT = 'EVIDENCE_CONFLICT'
REASON_INCOMPLETE_COVERAGE = 'INCOMPLETE_COVERAGE'
REASON_ANSWER_OK = 'ANSWER_OK'

REASON_CODES = frozenset({
    REASON_INTENT_UNRESOLVED,
    REASON_METRIC_UNRESOLVED,
    REASON_METRIC_AMBIGUOUS,
    REASON_METRIC_UNAUTHORIZED,
    REASON_RETRIEVAL_UNAVAILABLE,
    REASON_NO_RELEVANT_EVIDENCE,
    REASON_TARGET_NOT_RETRIEVED,
    REASON_FACTS_MISSING,
    REASON_CITATION_INVALID,
    REASON_EVIDENCE_CONFLICT,
    REASON_INCOMPLETE_COVERAGE,
    REASON_ANSWER_OK,
})

_BOUNDARY_KEYWORDS = ('知识模块', '知识库', '知识问答')

# E4 L-B: partial-coverage answering is deliberately narrow. It applies only to a
# normal small multi-metric ask (e.g. two metrics where one is unauthorized). When the
# ask exceeds this bound the legacy conservative refusal is kept intact, so the E1b
# overflow invariant ("overflow with partial evidence leaves no citations") still holds.
_PARTIAL_COVERAGE_MAX_METRICS = 2
_METRIC_INTENT_CUES = (
    '口径', '定义', '怎么算', '计算', '含义', '意思', '指标',
    '公式', '规则', '限制', 'null', '成熟', '解释', '说明',
)
_AMBIGUOUS_FAMILY_CUES = (
    '留存', 'retention', '收入', 'revenue', '付费', '转化', '用户',
)


def matching_metrics(query):
    normalized = unicodedata.normalize('NFKC', query).casefold()
    spans=[]
    for name,m in catalog.items():
        for label in (name,m['display_name'],*m['synonyms']):
            norm_label = unicodedata.normalize('NFKC', label).casefold()
            for match in re.finditer(re.escape(norm_label), normalized):
                spans.append((match.start(),match.end(),name))
    spans.sort(key=lambda x:-(x[1]-x[0]))
    accepted=[]
    for start,end,name in spans:
        if not any(a<=start and end<=b for a,b,_ in accepted):accepted.append((start,end,name))
    return {name for _,_,name in accepted}


def _is_ambiguous_unresolved(query, principal):
    normalized = unicodedata.normalize('NFKC', query).casefold()
    for cue in _AMBIGUOUS_FAMILY_CUES:
        if cue not in normalized:
            continue
        matched_authorized = 0
        for name, m in catalog.items():
            if not allowed_metric(principal, name):
                continue
            labels = (name, m['display_name'], *m['synonyms'])
            if any(cue in unicodedata.normalize('NFKC', label).casefold() for label in labels):
                matched_authorized += 1
                if matched_authorized >= 2:
                    return True
    return False


def _has_metric_explain_intent(query):
    normalized = unicodedata.normalize('NFKC', query).casefold()
    return any(cue in normalized for cue in _METRIC_INTENT_CUES)


def _supports_include_diagnostics(fn):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if 'include_diagnostics' in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _call_retriever(fn, query, principal, k=10):
    if _supports_include_diagnostics(fn):
        return fn(query, principal, k, include_diagnostics=True)
    return fn(query, principal, k)


def _sanitize_retrieved_chunks(chunks, principal):
    sanitized = []
    for c in chunks or ():
        if not isinstance(c, dict):
            continue
        roles = c.get('roles')
        if roles is not None and principal.role not in roles:
            continue
        metric = c.get('metric')
        if metric and not allowed_metric(principal, metric):
            continue
        sanitized.append({
            'chunk_id': c.get('chunk_id'),
            'metric': metric,
            'source_type': c.get('source_type'),
        })
    return sanitized


def _make_diag(
    *,
    intent,
    requested_metrics,
    resolution_method,
    retrieved_chunks,
    authorized_target_chunks,
    valid_citations,
    reason_code,
):
    return {
        'step': TRACE_STEP_KNOWLEDGE_DIAG,
        'intent': intent,
        'requested_metrics': list(requested_metrics),
        'resolution_method': resolution_method,
        'retrieved_chunks': list(retrieved_chunks),
        'authorized_target_chunks': list(authorized_target_chunks),
        'valid_citations': list(valid_citations),
        'reason_code': reason_code,
    }


def _valid_citation(chunk, principal, expected_index_id):
    if not isinstance(chunk, dict):
        return False
    path = chunk.get('path')
    paragraph = chunk.get('paragraph')
    chunk_id = chunk.get('chunk_id')
    if not isinstance(path, str) or not path.strip():
        return False
    if not isinstance(paragraph, (str, int)) or isinstance(paragraph, bool) or not str(paragraph).strip():
        return False
    if not isinstance(chunk_id, str) or not chunk_id.strip():
        return False
    if expected_index_id and chunk.get('index_id') != expected_index_id:
        return False
    roles = chunk.get('roles')
    if roles is not None and principal.role not in roles:
        return False
    if chunk.get('status', 'current') != 'current':
        return False
    metric = chunk.get('metric')
    if metric and not allowed_metric(principal, metric):
        return False
    return True


def _fact_signature(facts):
    return (
        facts.get('definition'),
        facts.get('caveats'),
        json.dumps(facts.get('query_constraints', {}), sort_keys=True, ensure_ascii=False),
    )


def _format_citation(chunk):
    cit = {k: chunk[k] for k in ('path', 'paragraph', 'chunk_id', 'index_id') if k in chunk}
    if 'source_locator' in chunk:
        cit['source_locator'] = chunk['source_locator']
    return cit


def _query_ngrams(query):
    q_norm = unicodedata.normalize('NFKC', query).casefold()
    stop_tokens = {'怎么', '么算', '怎么算', '定义', '口径', '计算', '规则', '指标', '未知', '神秘', '什么', '意思', '以及', '后的'}
    q_tokens = set(re.findall(r'[a-z0-9_]{2,}', q_norm))
    for run in re.findall(r'[\u4e00-\u9fff]{2,}', q_norm):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in stop_tokens:
                q_tokens.add(bg)
    return q_tokens - stop_tokens


def _authorized_semantic_candidates(query, chunks, principal, expected_index_id):
    """Supplement authorized authoritative metric candidates without using vector/RRF scores."""
    q_tokens = _query_ngrams(query)
    if not q_tokens:
        return set()
    candidates = set()
    for c in chunks:
        if not isinstance(c, dict):
            continue
        m = c.get('metric')
        if (
            not m
            or m not in catalog
            or not allowed_metric(principal, m)
            or c.get('source_type') != 'authoritative'
            or not c.get('facts')
            or not _valid_citation(c, principal, expected_index_id)
        ):
            continue
        facts = c['facts']
        fact_text = unicodedata.normalize(
            'NFKC',
            f"{facts.get('display_name', '')} {facts.get('definition', '')}",
        ).casefold()
        overlap = sum(1 for tok in q_tokens if tok in fact_text)
        if overlap >= 2:
            candidates.add(m)
    return candidates


_ADDITIVITY_TEXT = {
    'additive': 'additive（可按日直接加总）',
    'non_additive': 'non_additive（不可跨日直接加总，需重新去重或分别聚合）',
}


def _table_label(table_name):
    business = TABLE_BUSINESS_NAMES.get(table_name)
    return f'{business}（{table_name}）' if business else table_name


def _visible_part(part, meta, visible, filters=()):
    """Return (source, expr) only when the table and every referenced column are visible.

    Column gating mirrors lineage RBAC: a single unauthorized column drops the whole
    part (fail-closed) instead of rendering a partially attributed口径.
    """
    if not isinstance(part, dict):
        return None, ''
    source = str(part.get('source') or '').strip()
    if not source or source not in visible:
        return None, ''
    allowed_cols = visible.get(source)
    if not isinstance(allowed_cols, (set, frozenset, list, tuple)):
        return None, ''
    expr = str(part.get('expr') or '')
    strategy = meta.get('strategy') if isinstance(meta.get('strategy'), dict) else {}
    referenced = set(_extract_referenced_columns(expr, source))
    date_column = strategy.get('date_column')
    if isinstance(date_column, str) and date_column.strip():
        referenced |= set(_extract_referenced_columns(date_column, source))
    for flt in filters or ():
        referenced |= set(_extract_referenced_columns(str(flt), source))
    if referenced - set(allowed_cols):
        return None, ''
    return source, expr


def _catalog_measure_block(metric_name, principal):
    """Render authorized structural catalog metadata for one metric (E4 L-A).

    Reads metrics.catalog only (never chunk prose), emits no SQL statement, and
    gates every table/column through the same visible_tables() RBAC as lineage.
    """
    meta = catalog.get(metric_name)
    if not isinstance(meta, dict):
        return ''
    from . import lineage as lineage_module  # resolved at call time so RBAC overrides apply
    visible = lineage_module.visible_tables(principal)
    if not isinstance(visible, dict) or not visible:
        return ''
    limits = meta.get('query_constraints')
    if not isinstance(limits, dict):
        limits = {}
    filters = [str(f).strip() for f in (meta.get('filters') or []) if str(f).strip()]

    rendered = []
    for part_name in ('numerator', 'denominator'):
        part_filters = filters if part_name == 'numerator' else ()
        source, expr = _visible_part(meta.get(part_name), meta, visible, part_filters)
        if source:
            rendered.append((part_name, source, expr))
    for component in meta.get('components') or ():
        source, expr = _visible_part(component, meta, visible)
        if source:
            rendered.append(('component', source, expr))
    if not rendered:
        return ''

    sources = []
    for _, source, _expr in rendered:
        if source not in sources:
            sources.append(source)

    clauses = ['源表 ' + '、'.join(_table_label(s) for s in sources)]
    entity_key = str(meta.get('entity_key') or '').strip()
    if entity_key and any(entity_key in (visible.get(s) or ()) for s in sources):
        clauses.append(f'去重主键 {entity_key}')
    additivity = str(meta.get('time_additivity') or '').strip()
    if additivity:
        clauses.append('时间可加性 ' + _ADDITIVITY_TEXT.get(additivity, additivity))
    window = meta.get('observation_window')
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        clauses.append(f'观察窗口 {window} 天')
    scan_days = limits.get('max_scan_days')
    if isinstance(scan_days, int) and not isinstance(scan_days, bool):
        clauses.append(f'最大扫描天数 {scan_days} 天')
    lag_days = limits.get('maturity_lag_days')
    if isinstance(lag_days, int) and not isinstance(lag_days, bool):
        clauses.append(f'成熟延迟 {lag_days} 天')
    formulas = []
    for part_name, _source, expr in rendered:
        if not expr.strip():
            continue
        label = {'numerator': '分子', 'denominator': '分母'}.get(part_name, '抵扣项')
        formulas.append(f'{label} {expr.strip()}')
    if formulas:
        clauses.append('计算式 ' + '，'.join(formulas))
    if filters:
        clauses.append('固有过滤条件 ' + '、'.join(filters))
    return '口径要素：' + '；'.join(clauses) + '。'


_PER_USER_CUES = ('平均', '每个', '人均', '每人', '单均')
_NET_CUES = ('减去', '扣减', '扣除', '剩下的', '净额', '净值')
_MONEY_TOTAL_CUES = ('流水', '金额', '钱', '总额')
_COUNT_TOTAL_CUES = ('次数', '人数', '数量')
_RATIO_CUES = ('比例', '占比')
# A two-character metric alias is a hijack only when it sits inside a longer noun
# phrase as a modifier (发生退款 / 未扣退款), never when it heads the predicate.
_MODIFIER_CHARS = frozenset('生扣的减除续产后了掉')


def _aggregation_intent(query):
    """Classify the asked aggregation family from generic Chinese morphology."""
    norm = unicodedata.normalize('NFKC', query).casefold()
    if any(cue in norm for cue in _PER_USER_CUES):
        return 'per_user'
    if any(cue in norm for cue in _NET_CUES):
        return 'net'
    if any(cue in norm for cue in _MONEY_TOTAL_CUES):
        return 'money_total'
    if any(cue in norm for cue in _COUNT_TOTAL_CUES):
        return 'count_total'
    if any(cue in norm for cue in _RATIO_CUES):
        return 'ratio'
    return None


def _metric_family(metric_name):
    """Derive a metric's aggregation family from catalog structure, never from its id."""
    meta = catalog.get(metric_name)
    if not isinstance(meta, dict):
        return None
    strategy = meta.get('strategy') if isinstance(meta.get('strategy'), dict) else {}
    kind = strategy.get('kind')
    result_type = meta.get('result_type')
    display_name = str(meta.get('display_name') or '')
    if '人均' in display_name or kind == 'active_population_revenue_per_user':
        return 'per_user'
    if kind == 'net_difference':
        return 'net'
    if result_type == 'money':
        return 'money_total'
    if result_type == 'count':
        return 'count_total'
    if result_type == 'ratio':
        return 'ratio'
    return None


def _metric_text(metric_name):
    meta = catalog.get(metric_name) or {}
    return unicodedata.normalize(
        'NFKC',
        f"{meta.get('display_name', '')} {meta.get('definition', '')}",
    ).casefold()


def _short_alias_hijacked(query, wanted):
    """True iff every requested metric came only from <=2-character modifier usage."""
    norm = unicodedata.normalize('NFKC', query).casefold()
    if not wanted:
        return False
    for name in wanted:
        meta = catalog.get(name) or {}
        labels = [name, meta.get('display_name'), *(meta.get('synonyms') or [])]
        short_hits = 0
        for label in labels:
            if not isinstance(label, str):
                continue
            norm_label = unicodedata.normalize('NFKC', label).casefold()
            if len(norm_label) > 2 or len(norm_label) < 2:
                continue
            start = 0
            while True:
                idx = norm.find(norm_label, start)
                if idx == -1:
                    break
                if idx == 0 or norm[idx - 1] not in _MODIFIER_CHARS:
                    return False
                short_hits += 1
                start = idx + len(norm_label)
        if not short_hits:
            return False
    return True


def _arbitrate_metric(query, wanted, chunks, principal, expected_index_id):
    """E4 L-C: conservative retrieval arbitration against short-alias hijacking.

    Fires only when all of the following hold:
      1. every requested metric came from a <=2-character modifier-embedded label;
      2. the top-ranked chunk belongs to a metric that was not requested;
      3. a non-requested authoritative metric outranks the requested metric and its
         catalog family matches the asked aggregation family (per-user / net /
         money total / count total / ratio).
    Ranking inside the qualifying candidates: query-bigram overlap, then rank.
    """
    if not _short_alias_hijacked(query, wanted):
        return None
    tokens = _query_ngrams(query)
    if len(tokens) < 3 or not chunks:
        return None
    top_metric = chunks[0].get('metric') if isinstance(chunks[0], dict) else None
    if not top_metric or top_metric in wanted:
        return None
    intent = _aggregation_intent(query)
    if not intent:
        return None
    best = None
    for rank, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            continue
        metric = chunk.get('metric')
        if not metric or metric in wanted or metric not in catalog:
            continue
        if _metric_family(metric) != intent:
            continue
        if not allowed_metric(principal, metric):
            continue
        if chunk.get('source_type') != 'authoritative' or not chunk.get('facts'):
            continue
        if not _valid_citation(chunk, principal, expected_index_id):
            continue
        overlap = sum(1 for t in tokens if t in _metric_text(metric))
        if overlap < 1:
            continue
        key = (overlap, -rank)
        if best is None or key > best[0]:
            best = (key, metric)
    return best[1] if best else None


from agent.observability import record_knowledge_outcome, timed_stage


def _extract_reason_code(result):
    for item in reversed(result.get('trace') or []):
        if isinstance(item, dict) and item.get('reason_code'):
            return str(item['reason_code'])
    return None


def _classify_explain_outcome(result):
    if not isinstance(result, dict):
        return 'error'
    reason = _extract_reason_code(result)
    if reason == REASON_RETRIEVAL_UNAVAILABLE:
        return 'unavailable'
    if result.get('degraded'):
        return 'degraded'
    return 'ok'


@timed_stage("knowledge", classify_outcome=_classify_explain_outcome)
def explain(query, principal, retriever=None):
    result = _explain_impl(query, principal, retriever=retriever)
    try:
        record_knowledge_outcome(
            result.get('behavior'),
            _extract_reason_code(result),
            citation_count=len(result.get('citations') or []),
            degraded=bool(result.get('degraded')),
        )
    except Exception:
        pass
    return result


def _explain_impl(query,principal,retriever=None):
    from . import retrieve
    base=dict(behavior='refuse',answer='知识库中没有相关说明。',rows=[],sql=None,
              metric=None,definition='',data_as_of=None,trace=[],plan={},mode='knowledge_offline',citations=[],
              index_id=None,degraded=[],rerank=None,conflict=False,conflict_reason=None,conflict_metrics=[],definitions={})
    if match_injection_intent(query) is not None:
        base['answer']='知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL，知识文档不是可执行指令。'
        base['trace'].append(_make_diag(
            intent='injection_blocked',
            requested_metrics=[],
            resolution_method='injection_guard',
            retrieved_chunks=[],
            authorized_target_chunks=[],
            valid_citations=[],
            reason_code=REASON_INTENT_UNRESOLVED,
        ))
        return base
    wanted=matching_metrics(query)
    resolution_method='exact_catalog' if wanted else 'none'
    if not wanted:
        exp_wanted=resolve_experimental_aliases(query)
        if exp_wanted:
            wanted=exp_wanted
            resolution_method='controlled_alias_exp'
    if any(not allowed_metric(principal,m) for m in wanted):
        base['answer']='当前身份无权查询该范围，请联系管理员。'
        base['trace'].append(_make_diag(
            intent='metric_explain',
            requested_metrics=[],
            resolution_method=resolution_method,
            retrieved_chunks=[],
            authorized_target_chunks=[],
            valid_citations=[],
            reason_code=REASON_METRIC_UNAUTHORIZED,
        ))
        return base
    is_boundary_query = (not wanted) and any(t in query for t in _BOUNDARY_KEYWORDS)
    authorized_requested = sorted(wanted)
    if wanted:
        intent = 'metric_explain'
    elif is_boundary_query:
        intent = 'boundary_rule'
        resolution_method = 'boundary_rule'
    else:
        intent = 'metric_explain' if (_has_metric_explain_intent(query) or has_rag_intent(query)) else 'unresolved'
        resolution_method = 'none'
    try:
        result=_call_retriever(retriever or retrieve, query, principal, 10)
    except Exception:
        base['answer']='知识库不可用，请检查本地索引状态。'
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=[],
            authorized_target_chunks=[],
            valid_citations=[],
            reason_code=REASON_RETRIEVAL_UNAVAILABLE,
        ))
        return base
    index_id=result.get('index_id')
    degraded=list(result.get('degraded', []))
    rerank=result.get('rerank')
    chunks=result.get('chunks', [])
    sanitized_chunks=_sanitize_retrieved_chunks(chunks, principal)
    base.update(index_id=index_id,degraded=degraded,rerank=rerank)
    base['trace']=[dict(step='knowledge',index_id=index_id,degraded=degraded,hits=len(chunks))]
    if result['status']!='ok':
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=[],
            valid_citations=[],
            reason_code=REASON_RETRIEVAL_UNAVAILABLE,
        ))
        return base
    arbitrated=_arbitrate_metric(query, wanted, chunks, principal, index_id)
    if arbitrated:
        wanted={arbitrated}
        authorized_requested=sorted(wanted)
        resolution_method='retrieval_arbitrated'
    if is_boundary_query:
        allowed_text='知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL。无证据时明确拒答，知识文档不是可执行指令。'
        boundary_candidates=[
            c for c in chunks
            if isinstance(c, dict)
            and c.get('doc_id')=='knowledge-boundary'
            and c.get('path')=='docs/knowledge/approved_rules.json'
            and c.get('text')==allowed_text
            and (c.get('roles') is None or principal.role in c.get('roles'))
            and c.get('status', 'current')=='current'
            and (not c.get('metric') or allowed_metric(principal, c.get('metric')))
        ]
        rule=next((c for c in boundary_candidates if _valid_citation(c, principal, index_id)),None)
        if rule:
            base.update(behavior='answer',answer=allowed_text+f" 出处：[{rule['path']}#{rule['paragraph']}]。",
                        citations=[_format_citation(rule)])
            base['trace'].append(_make_diag(
                intent=intent,
                requested_metrics=[],
                resolution_method=resolution_method,
                retrieved_chunks=sanitized_chunks,
                authorized_target_chunks=[rule['chunk_id']],
                valid_citations=[rule['chunk_id']],
                reason_code=REASON_ANSWER_OK,
            ))
        else:
            if not chunks:
                boundary_reason=REASON_NO_RELEVANT_EVIDENCE
                target_ids=[]
            elif boundary_candidates:
                boundary_reason=REASON_CITATION_INVALID
                target_ids=[c['chunk_id'] for c in boundary_candidates if isinstance(c.get('chunk_id'), str) and c['chunk_id'].strip()]
            else:
                boundary_reason=REASON_TARGET_NOT_RETRIEVED
                target_ids=[]
            base['trace'].append(_make_diag(
                intent=intent,
                requested_metrics=[],
                resolution_method=resolution_method,
                retrieved_chunks=sanitized_chunks,
                authorized_target_chunks=target_ids,
                valid_citations=[],
                reason_code=boundary_reason,
            ))
        return base
    if not wanted:
        has_explain_cue = _has_metric_explain_intent(query) or has_rag_intent(query)
        ambiguous_cue = _is_ambiguous_unresolved(query, principal)
        if has_explain_cue and not ambiguous_cue:
            sem_candidates = _authorized_semantic_candidates(query, chunks, principal, index_id)
            if len(sem_candidates) == 1:
                wanted = sem_candidates
                authorized_requested = sorted(wanted)
                intent = 'metric_explain'
                resolution_method = 'semantic_candidate_authorized'
            elif len(sem_candidates) > 1:
                base['trace'].append(_make_diag(
                    intent='metric_explain',
                    requested_metrics=[],
                    resolution_method='semantic_candidate_ambiguous',
                    retrieved_chunks=sanitized_chunks,
                    authorized_target_chunks=[],
                    valid_citations=[],
                    reason_code=REASON_METRIC_AMBIGUOUS,
                ))
                return base
    if not wanted:
        if _is_ambiguous_unresolved(query, principal):
            unresolved_reason=REASON_METRIC_AMBIGUOUS
            unresolved_intent='metric_explain'
        elif _has_metric_explain_intent(query) or has_rag_intent(query):
            unresolved_reason=REASON_METRIC_UNRESOLVED
            unresolved_intent='metric_explain'
        else:
            unresolved_reason=REASON_INTENT_UNRESOLVED
            unresolved_intent='unresolved'
        base['trace'].append(_make_diag(
            intent=unresolved_intent,
            requested_metrics=[],
            resolution_method='none',
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=[],
            valid_citations=[],
            reason_code=unresolved_reason,
        ))
        return base
    if not chunks:
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=[],
            valid_citations=[],
            reason_code=REASON_NO_RELEVANT_EVIDENCE,
        ))
        return base
    target_chunks=[
        c for c in chunks
        if isinstance(c, dict)
        and c.get('metric') in wanted
        and allowed_metric(principal, c.get('metric'))
        and (c.get('roles') is None or principal.role in c.get('roles'))
        and c.get('status', 'current')=='current'
    ]
    authorized_target_ids=[
        c['chunk_id'] for c in target_chunks
        if isinstance(c.get('chunk_id'), str) and c['chunk_id'].strip()
    ]
    if not target_chunks:
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=[],
            valid_citations=[],
            reason_code=REASON_TARGET_NOT_RETRIEVED,
        ))
        return base
    target_with_facts=[c for c in target_chunks if c.get('facts')]
    if not target_with_facts:
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=authorized_target_ids,
            valid_citations=[],
            reason_code=REASON_FACTS_MISSING,
        ))
        return base
    choices=[c for c in target_with_facts if _valid_citation(c, principal, index_id)]
    valid_citation_ids=[c['chunk_id'] for c in choices]
    if not choices:
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=authorized_target_ids,
            valid_citations=[],
            reason_code=REASON_CITATION_INVALID,
        ))
        return base

    # Check authorized evidence consistency per requested metric before rendering.
    by_metric={}
    for c in choices:
        by_metric.setdefault(c['metric'], []).append(c)
    conflict_metrics=[]
    conflict_citations=[]
    for m, group in sorted(by_metric.items()):
        auth_group=[c for c in group if c.get('source_type')=='authoritative']
        inspect_group=auth_group or group
        sigs={}
        for c in inspect_group:
            sig=_fact_signature(c['facts'])
            sigs.setdefault(sig, c)
        if len(sigs)>1:
            conflict_metrics.append(m)
            for c in inspect_group:
                conflict_citations.append(_format_citation(c))
    if conflict_metrics:
        base.update(
            behavior='refuse',
            answer='已授权知识证据存在口径冲突，需人工裁决。',
            metric=conflict_metrics[0] if len(conflict_metrics)==1 else None,
            conflict=True,
            conflict_reason='conflicting_authorized_evidence',
            conflict_metrics=conflict_metrics,
            citations=conflict_citations,
        )
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=authorized_target_ids,
            valid_citations=valid_citation_ids,
            reason_code=REASON_EVIDENCE_CONFLICT,
        ))
        return base

    # Render only fixed typed fields originating from catalog, never chunk prose.
    lines=[]
    used=set()
    definitions={}
    for c in choices:
        if c['metric'] in used:continue
        used.add(c['metric']); f=c['facts']; limits=f['query_constraints']
        null_rules=[]
        if limits['maturity_lag_days']>0:null_rules.append(f"成熟度延迟 {limits['maturity_lag_days']} 天，未成熟的 cohort 按口径返回 NULL。")
        if f.get('strategy',{}).get('kind') in ('ratio','same_source_ratio','active_payer_ratio','user_event_intersection_ratio','active_population_revenue_per_user','cohort_roas','retention','derived_offset'):
            null_rules.append('分母为0返回 NULL；具体分母依本指标定义。')
        if 'null' in query.casefold() and not null_rules:null_rules.append('该指标没有成熟期限制；仅凭口径无法判定某次 NULL 的具体原因。')
        lineage_text=render_lineage_business_desc(query, c['metric'], principal, metric_catalog=catalog)
        measure_text=_catalog_measure_block(c['metric'], principal)
        line=(f"{f['display_name']}：{f['definition']}。注意：{f['caveats']}。"+measure_text+
              f"查询最多 {limits['max_query_days']} 天。"+''.join(null_rules)+lineage_text+
              f"出处：[{c['path']}#{c['paragraph']}]。")
        lines.append(line)
        definitions[c['metric']]=f['definition']
        base['citations'].append(_format_citation(c))
    if used != wanted:
        missing=sorted(set(wanted)-used)
        if used and len(wanted) <= _PARTIAL_COVERAGE_MAX_METRICS:
            # E4 L-B: partial coverage answers what was authorized instead of refusing wholesale.
            # reason_code stays INSIDE the frozen enum and keeps its honest meaning
            # (INCOMPLETE_COVERAGE), while behavior becomes `answer`; the missing part is
            # also surfaced in `degraded` (not part of knowledge_diag) plus one sentence.
            notice='本次未检索到 '+'、'.join(missing)+' 的授权口径，如需请单独提问。'
            single_metric=next(iter(used)) if len(used)==1 else None
            base.update(
                behavior='answer',
                answer='\n'.join(lines)+'\n'+notice,
                metric=single_metric,
                definition=definitions[single_metric] if single_metric else '',
                definitions=definitions,
                degraded=list(base.get('degraded') or [])+['partial_coverage:'+','.join(missing)],
            )
            base['trace'].append(_make_diag(
                intent=intent,
                requested_metrics=authorized_requested,
                resolution_method=resolution_method,
                retrieved_chunks=sanitized_chunks,
                authorized_target_chunks=authorized_target_ids,
                valid_citations=valid_citation_ids,
                reason_code=REASON_INCOMPLETE_COVERAGE,
            ))
            return base
        base['citations']=[]
        base['trace'].append(_make_diag(
            intent=intent,
            requested_metrics=authorized_requested,
            resolution_method=resolution_method,
            retrieved_chunks=sanitized_chunks,
            authorized_target_chunks=authorized_target_ids,
            valid_citations=valid_citation_ids,
            reason_code=REASON_INCOMPLETE_COVERAGE,
        ))
        return base
    single_metric=next(iter(used)) if len(used)==1 else None
    base.update(
        behavior='answer',
        answer='\n'.join(lines),
        metric=single_metric,
        definition=definitions[single_metric] if single_metric else '',
        definitions=definitions,
    )
    base['trace'].append(_make_diag(
        intent=intent,
        requested_metrics=authorized_requested,
        resolution_method=resolution_method,
        retrieved_chunks=sanitized_chunks,
        authorized_target_chunks=authorized_target_ids,
        valid_citations=valid_citation_ids,
        reason_code=REASON_ANSWER_OK,
    ))
    return base
