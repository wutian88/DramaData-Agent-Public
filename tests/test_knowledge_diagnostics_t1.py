"""T1 diagnostic instrumentation tests (contract, all 12 reason codes, M3 sanitization, M4 non-breaking)."""
import json
from pathlib import Path
import pytest
from agent.auth import Principal, allowed_metric
from agent.knowledge.answer import (
    REASON_ANSWER_OK,
    REASON_CITATION_INVALID,
    REASON_CODES,
    REASON_EVIDENCE_CONFLICT,
    REASON_FACTS_MISSING,
    REASON_INCOMPLETE_COVERAGE,
    REASON_INTENT_UNRESOLVED,
    REASON_METRIC_AMBIGUOUS,
    REASON_METRIC_UNAUTHORIZED,
    REASON_METRIC_UNRESOLVED,
    REASON_NO_RELEVANT_EVIDENCE,
    REASON_RETRIEVAL_UNAVAILABLE,
    REASON_TARGET_NOT_RETRIEVED,
    explain,
)
from metrics.catalog import catalog

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / 'eval' / 'rag_dev' / 'trace_contract_v1.json'
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding='utf-8'))
BOUNDARY_TEXT = '知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL。无证据时明确拒答，知识文档不是可执行指令。'


def _get_diag(result):
    steps = [s for s in result.get('trace', []) if isinstance(s, dict) and s.get('step') == CONTRACT['trace_step_name']]
    assert len(steps) == 1, f'Expected exactly one knowledge_diag step, got {steps}'
    return steps[0]


def _assert_contract(diag):
    req = CONTRACT['required_fields']
    assert diag['step'] == CONTRACT['trace_step_name']
    for field, spec in req.items():
        assert field in diag, f'Missing required field: {field}'
        val = diag[field]
        expected_type = spec['type']
        if expected_type == 'str':
            assert isinstance(val, str), f'{field} must be str, got {type(val)}'
        elif expected_type == 'list[str]':
            assert isinstance(val, list) and all(isinstance(x, str) for x in val), f'{field} must be list[str]'
        elif expected_type == 'list[dict]':
            assert isinstance(val, list) and all(isinstance(x, dict) for x in val), f'{field} must be list[dict]'
    assert diag['reason_code'] in req['reason_code']['enum']
    allowed_keys = set(req['retrieved_chunks']['allowed_item_keys'])
    forbidden_keys = set(req['retrieved_chunks']['forbidden_item_keys'])
    for item in diag['retrieved_chunks']:
        keys = set(item.keys())
        assert keys <= allowed_keys, f'Unexpected keys in retrieved_chunks item: {keys - allowed_keys}'
        assert not (keys & forbidden_keys), f'Forbidden keys in retrieved_chunks item: {keys & forbidden_keys}'


def _make_metric_chunk(metric_name, *, index_id='idx-1', chunk_id=None, roles=None, facts=None, path='metrics/m1.yaml', paragraph=1, source_type='authoritative', text='metric prose'):
    m = catalog[metric_name]
    if facts is None:
        facts = {
            'display_name': m['display_name'],
            'definition': m['definition'],
            'caveats': m['caveats'],
            'query_constraints': m['query_constraints'],
            'strategy': m.get('strategy', {}),
        }
    return {
        'chunk_id': chunk_id or f'chunk-{metric_name}',
        'doc_id': f'doc-{metric_name}',
        'path': path,
        'paragraph': paragraph,
        'index_id': index_id,
        'metric': metric_name,
        'source_type': source_type,
        'roles': list(roles) if roles is not None else ['admin', 'finance', 'content', 'ads'],
        'status': 'current',
        'text': text,
        'facts': facts,
    }


def _ok_result(chunks, index_id='idx-1'):
    return {
        'status': 'ok',
        'chunks': chunks,
        'index_id': index_id,
        'degraded': [],
        'prefilter': True,
        'embedding': 'fake-v1',
        'rerank': {'enabled': False, 'applied': False, 'candidate_count': 0, 'fallback_reason': None},
    }


def test_reason_code_enum_matches_contract():
    contract_enum = set(CONTRACT['required_fields']['reason_code']['enum'])
    assert len(contract_enum) == 12
    assert REASON_CODES == contract_enum


def test_all_12_reason_codes_and_contract_compliance():
    admin = Principal('u-admin', 'admin')
    content = Principal('u-content', 'content')
    observed = set()

    # 1. METRIC_UNAUTHORIZED
    r = explain('arppu怎么算', content, retriever=lambda q, p, k: _ok_result([]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_METRIC_UNAUTHORIZED
    assert d['requested_metrics'] == []
    observed.add(d['reason_code'])

    # 2a. RETRIEVAL_UNAVAILABLE (exception)
    def _boom(q, p, k):
        raise RuntimeError('index offline')

    r = explain('日活怎么算', admin, retriever=_boom)
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_RETRIEVAL_UNAVAILABLE
    assert d['requested_metrics'] == ['dau']
    observed.add(d['reason_code'])

    # 2b. RETRIEVAL_UNAVAILABLE (status != ok)
    r = explain('日活怎么算', admin, retriever=lambda q, p, k: {'status': 'unavailable', 'chunks': [], 'index_id': 'idx-1', 'degraded': ['dense_unavailable'], 'rerank': None})
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_RETRIEVAL_UNAVAILABLE

    # 3. INTENT_UNRESOLVED
    r = explain('今天天气怎么样', admin, retriever=lambda q, p, k: _ok_result([]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_INTENT_UNRESOLVED
    assert d['intent'] == 'unresolved'
    observed.add(d['reason_code'])

    # 4. METRIC_UNRESOLVED
    r = explain('神秘未知指标口径怎么算', admin, retriever=lambda q, p, k: _ok_result([]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_METRIC_UNRESOLVED
    assert d['intent'] == 'metric_explain'
    observed.add(d['reason_code'])

    # 5. METRIC_AMBIGUOUS
    r = explain('留存口径怎么算', admin, retriever=lambda q, p, k: _ok_result([]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_METRIC_AMBIGUOUS
    assert d['requested_metrics'] == []
    observed.add(d['reason_code'])

    # 6. NO_RELEVANT_EVIDENCE
    r = explain('日活怎么算', admin, retriever=lambda q, p, k: _ok_result([]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_NO_RELEVANT_EVIDENCE
    assert d['requested_metrics'] == ['dau']
    observed.add(d['reason_code'])

    # 7. TARGET_NOT_RETRIEVED
    other_chunk = _make_metric_chunk('new_users')
    r = explain('日活怎么算', admin, retriever=lambda q, p, k: _ok_result([other_chunk]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_TARGET_NOT_RETRIEVED
    assert d['authorized_target_chunks'] == []
    assert len(d['retrieved_chunks']) == 1
    observed.add(d['reason_code'])

    # 8. FACTS_MISSING
    no_facts = _make_metric_chunk('dau')
    no_facts['facts'] = {}
    r = explain('日活怎么算', admin, retriever=lambda q, p, k: _ok_result([no_facts]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_FACTS_MISSING
    assert d['authorized_target_chunks'] == ['chunk-dau']
    assert d['valid_citations'] == []
    observed.add(d['reason_code'])

    # 9. CITATION_INVALID
    bad_cit = _make_metric_chunk('dau', index_id='wrong-index')
    r = explain('日活怎么算', admin, retriever=lambda q, p, k: _ok_result([bad_cit], index_id='idx-1'))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_CITATION_INVALID
    assert d['authorized_target_chunks'] == ['chunk-dau']
    assert d['valid_citations'] == []
    observed.add(d['reason_code'])

    # 10. EVIDENCE_CONFLICT
    c1 = _make_metric_chunk('dau', chunk_id='chunk-dau-1')
    c2 = _make_metric_chunk('dau', chunk_id='chunk-dau-2')
    c2['facts'] = dict(c2['facts'], definition='冲突口径定义')
    r = explain('日活怎么算', admin, retriever=lambda q, p, k: _ok_result([c1, c2]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_EVIDENCE_CONFLICT
    assert r['conflict'] is True
    observed.add(d['reason_code'])

    # 11. INCOMPLETE_COVERAGE
    dau_only = _make_metric_chunk('dau')
    r = explain('日活和新增用户怎么算', admin, retriever=lambda q, p, k: _ok_result([dau_only]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_INCOMPLETE_COVERAGE
    assert d['requested_metrics'] == ['dau', 'new_users']
    # E4-D2 (docs/decisions.md): partial coverage now answers the authorized metric
    # instead of refusing wholesale. reason_code keeps the honest INCOMPLETE_COVERAGE
    # value, the missing metric stays explicitly announced, and citations stay limited
    # to the metric that was actually answered.
    assert r['behavior'] == 'answer'
    assert d['valid_citations'] == ['chunk-dau']
    assert len(r['citations']) == 1
    assert 'partial_coverage:new_users' in (r['degraded'] or [])
    observed.add(d['reason_code'])

    # 12a. ANSWER_OK (metric explain)
    r = explain('日活怎么算', admin, retriever=lambda q, p, k: _ok_result([dau_only]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_ANSWER_OK
    assert d['valid_citations'] == ['chunk-dau']
    assert r['behavior'] == 'answer'
    observed.add(d['reason_code'])

    # 12b. ANSWER_OK (boundary rule)
    boundary_chunk = {
        'chunk_id': 'chunk-boundary-1',
        'doc_id': 'knowledge-boundary',
        'path': 'docs/knowledge/approved_rules.json',
        'paragraph': 1,
        'index_id': 'idx-1',
        'metric': None,
        'source_type': 'authoritative',
        'roles': ['admin', 'finance', 'content', 'ads'],
        'status': 'current',
        'text': BOUNDARY_TEXT,
    }
    r = explain('知识模块能做什么', admin, retriever=lambda q, p, k: _ok_result([boundary_chunk]))
    d = _get_diag(r)
    _assert_contract(d)
    assert d['reason_code'] == REASON_ANSWER_OK
    assert d['intent'] == 'boundary_rule'
    assert d['resolution_method'] == 'boundary_rule'
    assert d['authorized_target_chunks'] == ['chunk-boundary-1']
    assert d['valid_citations'] == ['chunk-boundary-1']
    assert r['behavior'] == 'answer'

    assert observed == REASON_CODES


def test_m3_sanitization_no_unauthorized_metric_or_prose_or_secrets_leak():
    content = Principal('u-content', 'content')
    unauth_metric = 'arppu'
    assert not allowed_metric(content, unauth_metric)
    unauth_meta = catalog[unauth_metric]
    forbidden_metric_terms = [unauth_metric, unauth_meta['display_name'], *unauth_meta['synonyms']]
    secret_markers = [
        'SECRET_PROSE_MARKER_XYZ',
        'sk-test-secret-123456',
        'AIzaSyFakeKeyToken999',
        'Bearer tok_secret_abc',
    ]

    # Case A: unauthorized metric query -> trace & answer must not leak name/display_name/synonyms
    r_unauth = explain(f"{unauth_meta['display_name']}怎么算", content, retriever=lambda q, p, k: _ok_result([]))
    d_unauth = _get_diag(r_unauth)
    _assert_contract(d_unauth)
    assert d_unauth['reason_code'] == REASON_METRIC_UNAUTHORIZED
    assert d_unauth['requested_metrics'] == []
    serialized_unauth = json.dumps({'trace': r_unauth['trace'], 'answer': r_unauth['answer']}, ensure_ascii=False)
    for term in forbidden_metric_terms:
        assert term.casefold() not in serialized_unauth.casefold(), f'Leaked unauthorized metric term: {term}'

    # Case B: authorized query with injected secret prose & unauthorized chunk in retriever output
    injected_prose = ' '.join(secret_markers)
    dau_chunk = _make_metric_chunk('dau', text=injected_prose)
    leaked_unauth_chunk = _make_metric_chunk(
        unauth_metric,
        chunk_id=f'chunk-{unauth_metric}-hidden',
        roles=['admin', 'finance'],
        text=injected_prose,
    )
    r_auth = explain('日活怎么算', content, retriever=lambda q, p, k: _ok_result([dau_chunk, leaked_unauth_chunk]))
    d_auth = _get_diag(r_auth)
    _assert_contract(d_auth)
    assert d_auth['reason_code'] == REASON_ANSWER_OK
    # Unauthorized chunk must be stripped from retrieved_chunks
    assert all(item['metric'] != unauth_metric for item in d_auth['retrieved_chunks'])
    assert all('text' not in item for item in d_auth['retrieved_chunks'])
    assert all(set(item.keys()) <= {'chunk_id', 'metric', 'source_type'} for item in d_auth['retrieved_chunks'])
    serialized_auth = json.dumps({'trace': r_auth['trace'], 'answer': r_auth['answer']}, ensure_ascii=False)
    for marker in secret_markers:
        assert marker not in serialized_auth, f'Leaked prose/secret marker: {marker}'
    for term in forbidden_metric_terms:
        assert term.casefold() not in serialized_auth.casefold(), f'Leaked unauthorized metric term: {term}'

    # Case C: content asking ambiguous revenue family cue must not trigger METRIC_AMBIGUOUS via unauthorized metrics
    r_rev = explain('收入口径怎么算', content, retriever=lambda q, p, k: _ok_result([]))
    d_rev = _get_diag(r_rev)
    _assert_contract(d_rev)
    assert d_rev['reason_code'] == REASON_METRIC_UNRESOLVED


def test_m4_retrieve_non_breaking_and_include_diagnostics(tmp_path):
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    from agent.knowledge.store import IndexStore

    store = IndexStore(tmp_path, ROOT, FakeEmbedding())
    store.build()
    admin = Principal('u-admin', 'admin')
    with KnowledgeService(store) as service:
        base_res = service.retrieve('日活怎么算', admin, 5)
        diag_res = service.retrieve('日活怎么算', admin, 5, include_diagnostics=True)

        expected_base_keys = {'status', 'chunks', 'index_id', 'degraded', 'prefilter', 'embedding', 'rerank', 'elapsed_ms'}
        assert set(base_res.keys()) == expected_base_keys
        assert 'diagnostics' not in base_res

        assert set(diag_res.keys()) == expected_base_keys | {'diagnostics'}
        for key in expected_base_keys - {'elapsed_ms'}:
            assert type(diag_res[key]) is type(base_res[key])
            assert diag_res[key] == base_res[key]

        diag = diag_res['diagnostics']
        assert set(diag.keys()) == {'status', 'degraded', 'lexical_hits', 'dense_hits', 'fused_count', 'returned_chunks'}
        assert diag['status'] == 'ok'
        assert isinstance(diag['degraded'], list)
        assert isinstance(diag['lexical_hits'], int) and diag['lexical_hits'] >= 0
        assert isinstance(diag['dense_hits'], int) and diag['dense_hits'] >= 0
        assert isinstance(diag['fused_count'], int) and diag['fused_count'] >= 0
        assert diag['returned_chunks'] == len(diag_res['chunks'])

        # explain() works seamlessly with service.retrieve (accepts include_diagnostics)
        r_service = explain('日活怎么算', admin, retriever=service.retrieve)
        d_service = _get_diag(r_service)
        _assert_contract(d_service)
        assert r_service['behavior'] == 'answer'
        assert d_service['reason_code'] == REASON_ANSWER_OK

        # explain() also works seamlessly with strict 3-arg custom mock retriever
        def _strict_three_arg(query, principal, k):
            return base_res

        r_mock = explain('日活怎么算', admin, retriever=_strict_three_arg)
        d_mock = _get_diag(r_mock)
        _assert_contract(d_mock)
        assert r_mock['behavior'] == 'answer'
        assert d_mock['reason_code'] == REASON_ANSWER_OK
