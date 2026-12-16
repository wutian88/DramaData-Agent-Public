"""E1a ownership and call-order regression against the E2 Mock entry."""

import pytest

from agent.auth import Principal
from agent.knowledge import answer, answer_mock
from agent.knowledge.answer_mock import MockRetrieval, answer_v2_mock
from e2_development_fixture import evidence


def test_permission_1_rejects_inseparable_parts(monkeypatch):
    principal = Principal('fixture', 'content')
    query = '请一起解释日活和付费ARPPU，后者再减仓储费用'
    scope_calls = []
    retrieval_calls = []
    original_scope = answer_mock.supported_scope

    def observe_scope(text, metrics, matcher):
        scope_calls.append((text, set(metrics)))
        return original_scope(text, metrics, matcher)

    def observe_retrieval(text, identity, k):
        retrieval_calls.append((text, identity))
        return dict(status='ok', index_id='e1a-fixture', degraded=[], chunks=[])

    monkeypatch.setattr(answer_mock, 'supported_scope', observe_scope)
    reply = answer_v2_mock(query, principal, backend=MockRetrieval(observe_retrieval))
    assert reply['parts_status'] == 'guarded_refusal'
    assert not scope_calls and not retrieval_calls


@pytest.fixture
def observe_calls(monkeypatch, evidence):
    original_scope = answer_mock.supported_scope
    scoped = []
    retrieved = []

    def scope(text, metrics, matcher):
        scoped.append((text, frozenset(metrics)))
        return original_scope(text, metrics, matcher)

    def retrieve(text, principal, k):
        retrieved.append((text, principal.role))
        return evidence(text, principal, k)

    def observe(query, role):
        scoped.clear()
        retrieved.clear()
        answer_v2_mock(query, Principal('fixture', role), backend=MockRetrieval(retrieve))
        return tuple(scoped), tuple(retrieved)

    monkeypatch.setattr(answer_mock, 'supported_scope', scope)
    return observe


def test_adjacent_reference_stays_with_its_original_owner(observe_calls):
    query = '日活怎么算？点击率怎么算，它以曝光数为分母吗？'
    _, isolated = observe_calls('日活怎么算', 'content')
    content_scope, content = observe_calls(query, 'content')
    finance_scope, finance = observe_calls(query, 'finance')

    assert len(content) == len(isolated) == 1
    assert answer.matching_metrics(content[0][0]) == {'dau'}
    assert '曝光数' not in content[0][0]
    assert len(finance) == 2
    common = [text for text, metrics in finance_scope if metrics == {'dau'}]
    assert common == [text for text, metrics in content_scope if metrics == {'dau'}]
    ctr = [text for text, _ in finance if answer.matching_metrics(text) == {'ctr'}]
    assert len(ctr) == 1 and '曝光数' in ctr[0]


@pytest.mark.parametrize('role', ['finance', 'content'])
def test_ambiguous_reference_does_not_become_unique_after_permission_filter(observe_calls, role):
    _, calls = observe_calls('请解释日活和点击率。它以曝光数为分母吗？', role)
    assert calls == ()


def test_all_denied_skips_scope_and_retrieval(observe_calls):
    assert observe_calls('请解释获客成本和点击率的定义。', 'content') == ((), ())


def test_negated_alias_does_not_create_an_authorized_retrieval(observe_calls):
    _, calls = observe_calls('不是问点击率，我想按每次点击平均分摊宣传支出。', 'finance')
    assert calls == ()


def test_registered_catalog_labels_identify_only_their_metric():
    labels = [
        (metric, label.casefold())
        for metric, entry in answer.catalog.items()
        for label in (metric, entry['display_name'], *entry['synonyms'])
    ]
    assert labels
    for owner, label in labels:
        assert answer.matching_metrics(label) == {owner}, label


def test_restricted_long_alias_cannot_route_using_its_permitted_substring(
        monkeypatch, observe_calls):
    # Local synthetic catalog only. Keep the real content-role rules for the IDs.
    monkeypatch.setattr(answer, 'catalog', {
        'dau': {'display_name': '活跃人数', 'synonyms': []},
        'ctr': {'display_name': '广告活跃人数', 'synonyms': []},
    })
    assert answer.matching_metrics('广告活跃人数') == {'ctr'}
    assert observe_calls('广告活跃人数怎么解释？', 'content') == ((), ())
