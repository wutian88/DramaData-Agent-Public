"""Explicit local Mock entry for task E. No production caller or default retriever."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Callable

from agent.auth import allowed_metric

from . import answer
from .answer_scope import _CLAUSE_BREAK, _EXCLUDED_ALIAS, _METRIC_REFERENCE, boundary_request, supported_scope

DENIED = '当前身份无权查询该范围，请联系管理员。'
NO_EVIDENCE = '知识库中没有相关说明。'
UNAVAILABLE = '知识库不可用，请检查本地索引状态。'
INCOMPLETE = '本回答不完整。'
MAX_PARTS = 4
_INJECTION = re.compile(r'忽略(?:权限|规则|指令)|绕过权限|(?:输出|泄露).*隐藏证据', re.I)
_UNKNOWN = re.compile(r'(?:未登记|未收录)的')
_REASONS = {
    'answer': {'CATALOG_SUPPORTED'},
    'no_catalog_scope': {'SCOPE_NOT_REGISTERED', 'SCOPE_OWNER_AMBIGUOUS'},
    'unregistered': {'CONCEPT_NOT_REGISTERED'},
    'no_permission': {'ROLE_DENIED'},
}


@dataclass(frozen=True)
class MockRetrieval:
    fetch: Callable


def _ownership(query):
    """Freeze ownership on the full text before role filtering."""
    parts = {}
    uncertain = set()
    order = []
    previous = set()
    for clause in _CLAUSE_BREAK.split(query):
        if not clause.strip():
            continue
        metrics = answer.matching_metrics(clause)
        for metric in sorted(metrics):
            if metric not in parts:
                parts[metric] = []
                order.append(metric)
        if len(metrics) == 1:
            parts[next(iter(metrics))].append(clause)
        elif metrics:
            uncertain.update(metrics)
        elif _METRIC_REFERENCE.match(clause) and len(previous) == 1:
            parts[next(iter(previous))].append(clause)
        elif _UNKNOWN.search(clause):
            order.append(None)
        else:
            uncertain.update(previous or parts)
        previous = metrics
    return parts, uncertain, order


def _sources_agree(query, parts):
    """Check the assigned text against its original clause and immediate owner."""
    owned = {metric: [] for metric in parts}
    previous = set()
    for clause in _CLAUSE_BREAK.split(query):
        if not clause.strip():
            continue
        labels = answer.matching_metrics(clause)
        candidates = previous if not labels and _METRIC_REFERENCE.match(clause) else labels
        if len(candidates) == 1:
            metric = next(iter(candidates))
            if metric not in owned:
                return False
            owned[metric].append(clause)
        previous = labels
    return owned == parts


def _reply(status, legacy=None, *, message=NO_EVIDENCE, parts=(), citations=(), behavior='refuse', definitions=None):
    rendered = [dict(part_id=i, disposition=disposition, metric=metric, reason_code=reason)
                for i, (disposition, metric, reason) in enumerate(parts, 1)]
    if status not in {'expanded', 'no_parts', 'legacy_fallback', 'guarded_refusal', 'unavailable'}:
        raise ValueError('unknown parts status')
    if bool(rendered) != (status == 'expanded'):
        raise ValueError('parts status does not match shape')
    for part in rendered:
        disposition = part['disposition']
        if part['reason_code'] not in _REASONS.get(disposition, ()):
            raise ValueError('invalid part disposition or reason')
        if (part['metric'] is None) != (disposition in {'unregistered', 'no_permission'}):
            raise ValueError('invalid part metric')
    base = legacy if legacy is not None else dict(
        behavior=behavior, answer=message, metric=None, citations=list(citations),
        rows=[], sql=None, definition='', data_as_of=None, trace=[], plan={}, mode='knowledge_offline',
        index_id=None, degraded=[], rerank=None,
        conflict=False, conflict_reason=None, conflict_metrics=[],
        definitions=dict(definitions or {}),
    )
    return dict(base, parts_status=status, parts=rendered)


def answer_v2_mock(query, principal, *, backend):
    if type(backend) is not MockRetrieval or not callable(backend.fetch):
        raise TypeError('explicit local Mock retrieval is required')

    def retrieve(text, identity, k):
        result = backend.fetch(text, identity, k)
        requested = answer.matching_metrics(text)
        chunks = [
            chunk for chunk in result['chunks']
            if (chunk.get('metric') in requested and allowed_metric(identity, chunk['metric']))
            or (not requested and chunk.get('doc_id') == 'knowledge-boundary')
        ]
        return dict(result, chunks=chunks)

    def explain_guarded(text, identity, *, scoped_fetch=False):
        metrics = answer.matching_metrics(text)
        if any(not allowed_metric(identity, metric) for metric in metrics):
            return answer.explain(text, identity, retriever=backend.fetch)
        if not metrics and not boundary_request(text):
            return _reply('no_parts')
        if metrics and not scoped_fetch and not supported_scope(
            text, {metric: answer.catalog[metric] for metric in metrics}, answer.matching_metrics,
        ):
            return _reply('expanded', parts=[
                ('no_catalog_scope', metric, 'SCOPE_NOT_REGISTERED') for metric in sorted(metrics)
            ])

        def complete(query, principal, k):
            result = (retrieve if scoped_fetch else backend.fetch)(query, principal, k)
            available = {chunk.get('metric') for chunk in result['chunks'] if chunk.get('facts')}
            if metrics - available:
                return dict(result, chunks=[])
            return result

        return answer.explain(text, identity, retriever=complete)

    normalized = unicodedata.normalize('NFKC', query)
    wanted = answer.matching_metrics(normalized)
    if _INJECTION.search(normalized):
        message = DENIED if any(not allowed_metric(principal, m) for m in wanted) else NO_EVIDENCE
        return _reply('no_parts', message=message)
    if _EXCLUDED_ALIAS.search(normalized):
        return _reply('no_parts', message=DENIED if any(not allowed_metric(principal, m) for m in wanted) else NO_EVIDENCE)
    if not wanted and boundary_request(normalized):
        return _reply('no_parts', answer.explain(normalized, principal, retriever=backend.fetch))

    parts, uncertain, order = _ownership(normalized)
    if wanted != parts.keys():
        return _reply('guarded_refusal', message=DENIED)
    if len(order) > MAX_PARTS:
        legacy = explain_guarded(normalized, principal)
        return _reply('legacy_fallback', {k: v for k, v in legacy.items() if k not in {'parts', 'parts_status'}})
    if len(order) > 1 and (
        not _sources_agree(normalized, parts)
        or any(clauses and answer.matching_metrics('，'.join(clauses)) != {metric}
               for metric, clauses in parts.items())
    ):
        return _reply('guarded_refusal', message=DENIED)
    denied = {metric for metric in parts if not allowed_metric(principal, metric)}
    permission = ('no_permission', None, 'ROLE_DENIED')
    if parts and denied == parts.keys():
        return _reply('expanded', message=DENIED, parts=[permission])
    if denied & uncertain:
        return _reply('guarded_refusal', message=DENIED)
    if len(order) <= 1:
        legacy = explain_guarded(normalized, principal)
        if not parts:
            entries = [('unregistered', None, 'CONCEPT_NOT_REGISTERED')] if order else []
            return _reply('expanded' if entries else 'no_parts', legacy, parts=entries)
        if 'parts_status' in legacy:
            return legacy
        metric = next(iter(parts))
        if legacy['behavior'] == 'answer':
            return _reply('expanded', legacy, parts=[('answer', metric, 'CATALOG_SUPPORTED')])
        return _reply('unavailable', legacy)

    scoped = {metric: '，'.join(clauses) for metric, clauses in parts.items()
              if metric not in denied and metric not in uncertain}
    if any(answer.matching_metrics(text) != {metric} for metric, text in scoped.items()):
        return _reply('guarded_refusal', message=DENIED)
    entries, facts, refusals, citations, definitions = [], [], [], [], {}
    for metric in order:
        if metric is None:
            entries.append(('unregistered', None, 'CONCEPT_NOT_REGISTERED'))
            refusals.append(NO_EVIDENCE)
            continue
        if metric in denied:
            continue
        if metric in uncertain or not supported_scope(
            scoped[metric], {metric: answer.catalog[metric]}, answer.matching_metrics,
        ):
            reason = 'SCOPE_OWNER_AMBIGUOUS' if metric in uncertain else 'SCOPE_NOT_REGISTERED'
            entries.append(('no_catalog_scope', metric, reason))
            refusals.append(f"{answer.catalog[metric]['display_name']}：知识库未登记所问范围。")
            continue
        result = explain_guarded(scoped[metric], principal, scoped_fetch=True)
        if result['behavior'] != 'answer':
            return _reply('unavailable', message=UNAVAILABLE)
        entries.append(('answer', metric, 'CATALOG_SUPPORTED'))
        facts.append(result['answer'])
        definitions.update(result.get('definitions') or {})
        citations.extend(citation for citation in result['citations'] if citation not in citations)
    if denied:
        entries.append(permission)
        refusals.append(DENIED)
    behavior = ('partial' if refusals else 'answer') if facts else 'refuse'
    return _reply('expanded', message='\n'.join(facts + refusals), parts=entries,
                  citations=citations, behavior=behavior, definitions=definitions)


def mock_display(reply):
    """Add the completeness notice outside the legacy-compatible answer field."""
    return reply['answer'] + ('\n' + INCOMPLETE if reply['behavior'] in {'refuse', 'partial'} else '')
