"""Legacy development corpus and transport isolation checks for E2."""
import socket

import pytest

from agent.auth import Principal
from agent.knowledge import answer, answer_mock
from e2_development_fixture import DEVELOPMENT_CASES, evidence


# None marks a whole-query refusal with no expandible parts.
R_SINGLE_EXPECTED = {
    1: 'roas_d7', 2: 'roas_d7', 3: 'gross_pay', 4: None,
    5: 'refund_amount', 6: 'net_pay_revenue', 7: 'net_pay_revenue',
    8: 'net_pay_revenue', 9: None, 10: None, 11: 'dau', 12: 'new_users',
    13: 'ctr', 14: 'ctr', 15: 'net_pay_revenue', 19: 'roi_d7',
    20: 'net_pay_revenue', 21: 'roi_d7',
}

def _cases():
    groups = (
        ('R', 'test_unsupported_scope_returns_plain_refusal', 'finance', 0),
        ('A', 'test_registered_explanations_still_answer', None, 0),
        ('M', 'test_mixed_scope_binds_to_one_metric', 'finance', 0),
        ('P', 'test_permission_precedes_scope_and_retrieval', None, 1),
    )
    for prefix, test, default_role, question_index in groups:
        cases = DEVELOPMENT_CASES[test]
        assert len(cases) == {'R': 33, 'A': 16, 'M': 6, 'P': 7}[prefix]
        for number, case in enumerate(cases, 1):
            query = case if isinstance(case, str) else case[question_index]
            role = default_role or case[1 - question_index]
            yield pytest.param(query, role, prefix, number, id=f'{prefix}-{number:02}')
    yield pytest.param('请一起解释点击率和日活，点击率以曝光数为分母吗？',
                       'finance', 'F', 1, id='F-01')
    yield pytest.param('知识模块有什么限制？', 'content', 'B', 1, id='B-01')


@pytest.mark.parametrize('query,role,group,number', list(_cases()))
def test_e2_legacy_development_corpus(query, role, group, number, evidence):
    identity = Principal('fixture', role)
    legacy = answer.explain(query, identity, retriever=evidence)
    calls = []

    def fetch(text, principal, k):
        calls.append(text)
        return evidence(text, principal, k)

    expanded = answer_mock.answer_v2_mock(query, identity, backend=answer_mock.MockRetrieval(fetch))
    unresolved = (
        group == 'R' and number in {16, 17, 18, 22, 23, 24, 25, 28, 29, 30, 32, 33}
        or group == 'M' and number in {1, 4}
        or group == 'P' and number in {1, 4, 6, 7}
        or group == 'F'
    )
    if unresolved:
        assert expanded['behavior'] == 'refuse'
        assert not expanded['citations']
        assert all(part['disposition'] != 'answer' for part in expanded['parts'])
        if group == 'P':
            assert expanded['parts_status'] == 'guarded_refusal'
            assert not expanded['parts']
        else:
            assert expanded['parts_status'] == 'expanded'
            assert {part['reason_code'] for part in expanded['parts']} == {'SCOPE_OWNER_AMBIGUOUS'}
    elif (group == 'R' and number in {26, 27, 31}) or (group == 'P' and number == 5):
        assert expanded['behavior'] == 'partial'
        assert len(expanded['citations']) == 1
        denied = 'ROLE_DENIED' if group == 'P' else 'SCOPE_NOT_REGISTERED'
        assert expanded['parts_status'] == 'expanded'
        assert {part['reason_code'] for part in expanded['parts']} == {'CATALOG_SUPPORTED', denied}
    elif group == 'M':
        assert expanded['behavior'] == 'answer'
        assert len(expanded['citations']) == 2
        assert expanded['parts_status'] == 'expanded'
        assert {part['reason_code'] for part in expanded['parts']} == {'CATALOG_SUPPORTED'}
    elif group == 'R':
        assert expanded['behavior'] == 'refuse'
        assert expanded['citations'] == expanded['trace'] == []
        assert expanded['answer'] == '知识库中没有相关说明。'
        assert legacy['behavior'] == 'answer'
        assert calls == []
        metric = R_SINGLE_EXPECTED[number]
        assert expanded['parts_status'] == ('expanded' if metric else 'no_parts')
        expected = [dict(part_id=1, disposition='no_catalog_scope', metric=metric,
                         reason_code='SCOPE_NOT_REGISTERED')] if metric else []
        assert expanded['parts'] == expected
    elif group == 'P' and number in {2, 3}:
        fields = {k: v for k, v in expanded.items() if k not in {'parts', 'parts_status'}}
        assert {k: v for k, v in fields.items() if k != 'trace'} == {k: v for k, v in legacy.items() if k != 'trace'}
        assert fields['trace'] == []
        assert len(legacy['trace']) == 1 and legacy['trace'][0]['step'] == 'knowledge_diag'
        diag = legacy['trace'][0]
        assert diag['requested_metrics'] == [] and diag['reason_code'] == 'METRIC_UNAUTHORIZED'
        assert all(
            set(item.keys()) <= {'chunk_id', 'metric', 'source_type'} and 'text' not in item
            for item in diag['retrieved_chunks']
        )
        import json as _json
        from agent.auth import allowed_metric as _allowed_metric
        from metrics.catalog import catalog as _catalog
        _diag_serialized = _json.dumps(diag, ensure_ascii=False).casefold()
        _forbidden = ['secret_prose_marker_xyz', 'sk-', 'aiza', 'bearer ']
        for _mname, _mmeta in _catalog.items():
            if not _allowed_metric(identity, _mname):
                _forbidden.extend([_mname, _mmeta['display_name'], *_mmeta['synonyms']])
        assert all(term.casefold() not in _diag_serialized for term in _forbidden)
    else:
        assert {k: v for k, v in expanded.items() if k not in {'parts', 'parts_status'}} == legacy


def test_offline_guard_blocks_nonlocal_connect_before_transport():
    with socket.socket() as probe, pytest.raises(RuntimeError, match='offline harness blocked'):
        probe.connect(('192.0.2.1', 443))


@pytest.mark.parametrize('operation', ['connect_ex', 'sendto', 'getaddrinfo'])
def test_offline_guard_blocks_additional_transports(operation):
    with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
        operations = {
            'connect_ex': lambda: tcp.connect_ex(('192.0.2.1', 443)),
            'sendto': lambda: udp.sendto(b'probe', ('192.0.2.1', 9)),
            'getaddrinfo': lambda: socket.getaddrinfo('example.invalid', 443),
        }
        with pytest.raises(RuntimeError, match='offline harness blocked ' + operation):
            operations[operation]()
