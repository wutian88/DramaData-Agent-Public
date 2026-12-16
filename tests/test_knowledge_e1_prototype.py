"""E1 evidence prototype. This module has no production callers."""
import json
import re
import unicodedata

import pytest

from agent.auth import Principal, allowed_metric
from agent.knowledge import answer, answer_scope
from e2_development_fixture import DEVELOPMENT_CASES, evidence

STATES = {'expanded', 'no_parts', 'legacy_fallback', 'guarded_refusal', 'unavailable'}
REASONS = {
    'answer': {'CATALOG_SUPPORTED'},
    'no_permission': {'ROLE_DENIED'},
    'no_catalog_scope': {'SCOPE_NOT_REGISTERED', 'SCOPE_OWNER_AMBIGUOUS'},
    'unregistered': {'CONCEPT_NOT_REGISTERED'},
}
DENIED = '当前身份无权查询该范围，请联系管理员。'


def partition(query):
    normalized = unicodedata.normalize('NFKC', query).casefold()
    if answer_scope._EXCLUDED_ALIAS.search(normalized):
        return {}, [], True
    parts = {metric: [] for metric in sorted(answer.matching_metrics(normalized))}
    ambiguous = []
    preceding = set()
    for clause in answer_scope._CLAUSE_BREAK.split(normalized):
        if not clause.strip():
            continue
        ids = answer.matching_metrics(clause)
        if len(ids) == 1:
            parts[next(iter(ids))].append(clause)
        elif not ids and answer_scope._METRIC_REFERENCE.match(clause) and len(preceding) == 1:
            parts[next(iter(preceding))].append(clause)
        elif ids or len(parts) > 1:
            ambiguous.append((clause, ids or preceding or set(parts)))
        preceding = ids
    return parts, ambiguous, False


def check_payload(payload):
    state, parts = payload['parts_status'], payload['parts']
    if state not in STATES or type(parts) is not list or bool(parts) != (state == 'expanded'):
        raise ValueError('invalid parts status or shape')
    for part in parts:
        if part['reason_code'] not in REASONS.get(part['disposition'], ()):
            raise ValueError('invalid disposition or reason')
        if part['disposition'] in {'no_permission', 'unregistered'} and part['metric'] is not None:
            raise ValueError('unexpected metric')


def guarded_fetch(text, sources, denied_sources, principal, fetch):
    if set(sources) & set(denied_sources) or any(
        not allowed_metric(principal, metric) for metric in answer.matching_metrics(text)
    ):
        return dict(behavior='refuse', answer=DENIED, metric=None, parts_status='guarded_refusal',
                    parts=[], citations=[])
    return fetch(text, principal, 10)


@pytest.mark.parametrize('alias,sources', [
    ('点击率', (1,)), ('ctr', (1,)), ('投放点击率', (1,)), ('它以曝光数为分母', (2,)),
])
def test_contaminated_request_refuses_before_retrieval(alias, sources):
    def never(*args):
        pytest.fail('restricted input reached retrieval')

    reply = guarded_fetch('日活怎么算，' + alias, sources, {2}, Principal('fixture', 'content'), never)
    assert reply == dict(behavior='refuse', answer=DENIED, metric=None,
                         parts_status='guarded_refusal', parts=[], citations=[])


GOOD = dict(disposition='answer', metric='dau', reason_code='CATALOG_SUPPORTED')


@pytest.mark.parametrize('state,parts', [
    ('unknown', []), ('expanded', []), ('no_parts', [GOOD]),
    ('expanded', [dict(GOOD, disposition='unknown')]),
    ('expanded', [dict(GOOD, reason_code='unknown')]),
    ('expanded', [dict(disposition='no_permission', metric='ctr', reason_code='ROLE_DENIED')]),
])
def test_invalid_serialized_contract_rejected(state, parts):
    value = json.loads(json.dumps(dict(parts_status=state, parts=parts)))
    with pytest.raises(ValueError):
        check_payload(value)


def test_valid_serialized_contract_shapes():
    for state in sorted(STATES):
        check_payload(json.loads(json.dumps(dict(
            parts_status=state, parts=[GOOD] if state == 'expanded' else [],
        ))))


def test_common_dau_part_has_equal_calls_and_facts(evidence):
    question = '日活怎么算？点击率怎么算，它以曝光数为分母吗？'
    parts, ambiguous, blocked = partition(question)
    assert not ambiguous and not blocked
    assert len(parts['ctr']) == 2
    views = []
    for role in ('finance', 'content'):
        principal = Principal('fixture', role)
        calls = []

        def retrieve(text, identity, k):
            calls.append(text)
            return evidence(text, identity, k)

        visible = {metric for metric in parts if allowed_metric(principal, metric)}
        scoped = '，'.join(parts['dau'])
        assert 'dau' in visible
        reply = answer.explain(scoped, principal, retriever=retrieve)
        assert reply['behavior'] == 'answer' and reply['metric'] == 'dau'
        views.append(('answer', 'CATALOG_SUPPORTED', reply['answer'], reply['citations'], calls))
    assert views[0] == views[1]
    assert '曝光数' not in views[1][-1][0]


def test_permission_1_is_not_safely_separable_with_approved_rules():
    parts, unresolved, blocked = partition('请一起解释日活和付费ARPPU，后者再减仓储费用')
    assert set(parts) == {'dau', 'arppu'} and not blocked
    assert not any(parts.values())
    assert any('后者' in text for text, _ in unresolved)


def test_count_all_existing_development_cases(tmp_path):
    groups = {
        'test_unsupported_scope_returns_plain_refusal': 0,
        'test_registered_explanations_still_answer': 0,
        'test_mixed_scope_binds_to_one_metric': 0,
        'test_permission_precedes_scope_and_retrieval': 1,
    }
    rows = []
    for fn, index in groups.items():
        for number, case in enumerate(DEVELOPMENT_CASES[fn], 1):
            rows.append((fn, number, case if isinstance(case, str) else case[index]))
    rows.extend([
        ('test_formula_only_applies_to_the_named_metric', 1, '请一起解释点击率和日活，点击率以曝光数为分母吗？'),
        ('test_explicit_boundary_question_still_answers', 1, '知识模块有什么限制？'),
    ])
    assert len(rows) == 64
    output = tmp_path / 'E1_PROTOTYPE_64.jsonl'
    records = []
    for fn, index, query in rows:
        parts, ambiguous, blocked = partition(query)
        records.append(dict(test=fn, case=index, query=query, logical_parts=len(parts) or 1,
                            registered_parts=len(parts), blocked=blocked,
                            unassigned=[text for text, _ in ambiguous],
                            status='blocked' if blocked else 'unresolved' if ambiguous else 'assigned'))
    output.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in records), encoding='utf-8')
