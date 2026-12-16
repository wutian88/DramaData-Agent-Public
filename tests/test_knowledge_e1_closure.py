"""Isolated E1 mock evidence for permission #1 and the completeness notice."""

import json

import pytest

from agent.auth import Principal
from agent.knowledge import answer, answer_mock
from e2_development_fixture import evidence
from test_knowledge_e1_prototype import DENIED, guarded_fetch, partition


def test_permission_1_refuses_without_disclosure_and_mock_notices(evidence, monkeypatch):
    question = '请一起解释日活和付费ARPPU，后者再减仓储费用'
    parts, unresolved, blocked = partition(question)
    assert set(parts) == {'dau', 'arppu'} and not blocked
    assert not any(parts.values()) and len(unresolved) == 2
    principal = Principal('fixture', 'content')

    def never(*args):
        pytest.fail('whole refusal must precede validation and retrieval')

    with monkeypatch.context() as patch:
        patch.setattr(answer_mock, 'supported_scope', never)
        actual = answer_mock.answer_v2_mock(question, principal, backend=answer_mock.MockRetrieval(never))
    assert actual['parts_status'] == 'guarded_refusal'
    assert actual['parts'] == actual['citations'] == actual['trace'] == []
    assert answer_mock.mock_display(actual) == DENIED + '\n本回答不完整。'
    legacy = answer.explain(question, principal, retriever=never)
    assert legacy['behavior'] == 'refuse' and legacy['answer'] == DENIED
    assert legacy['metric'] is None and not legacy['citations']
    assert len(legacy['trace']) == 1 and legacy['trace'][0]['step'] == 'knowledge_diag'
    diag = legacy['trace'][0]
    assert diag['requested_metrics'] == [] and diag['reason_code'] == 'METRIC_UNAUTHORIZED'
    assert all(
        set(item.keys()) <= {'chunk_id', 'metric', 'source_type'} and 'text' not in item
        for item in diag['retrieved_chunks']
    )
    from metrics.catalog import catalog as _catalog
    _arppu = _catalog['arppu']
    _diag_serialized = json.dumps(diag, ensure_ascii=False).casefold()
    assert all(term.casefold() not in _diag_serialized for term in (
        'arppu', _arppu['display_name'], *_arppu['synonyms'],
        '付费人均收入', '仓储费用', 'fake_restricted_value_91357',
        'secret_prose_marker_xyz', 'sk-', 'aizasy', 'bearer ',
    ))

    guarded = guarded_fetch(question, (1, 2), {1, 2}, principal, never)
    assert guarded == dict(behavior='refuse', answer=DENIED, metric=None,
                           parts_status='guarded_refusal', parts=[], citations=[])

    # The notice belongs to the mock presentation. The legacy fields stay exact.
    notice = '本回答不完整。'
    visible = answer.explain('日活怎么算？', principal, retriever=evidence)
    assert visible['behavior'] == 'answer' and visible['metric'] == 'dau'
    partial = dict(behavior='partial', answer=visible['answer'] + '\n' + DENIED,
                   citations=visible['citations'])
    presentations = [dict(reply, answer=reply['answer'] + '\n' + notice)
                     for reply in (guarded, partial)]
    assert presentations[0]['answer'] == DENIED + '\n' + notice
    assert all(reply['answer'].splitlines()[-1] == notice for reply in presentations)
    for reply in presentations:
        serialized = json.dumps(reply, ensure_ascii=False).casefold()
        assert all(term not in serialized for term in (
            'arppu', '付费人均收入', '仓储费用', 'fake_restricted_value_91357'))
