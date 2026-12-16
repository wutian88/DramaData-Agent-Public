"""E4 knowledge-synthesis unit tests: L-A field completion, L-B partial coverage, L-C arbitration.

Pure additions on top of the frozen T4-1B / E1-E3 suites: no existing assertion is
relaxed here, and no protected asset (m1.yaml, trace contract, scoring rules,
guard) is touched. Every case runs fully offline through `agent.knowledge.answer.
explain` with a stub retriever, so no index or network access is required.
"""
from __future__ import annotations

import json

import pytest

from agent.auth import Principal, visible_tables
from agent.knowledge import answer, lineage
from eval.rag_dev import scorer
from metrics.catalog import catalog

INDEX_ID = 'idx-e4-synthesis'

_SQL_STATEMENT_TOKENS = (
    'select ',
    ' from ',
    ' join ',
    'group by',
    'where ',
    '```',
    '`',
)


def _facts(metric_id):
    meta = catalog[metric_id]
    return {
        'display_name': meta['display_name'],
        'definition': meta['definition'],
        'caveats': meta['caveats'],
        'query_constraints': dict(meta.get('query_constraints') or {}),
        'strategy': dict(meta.get('strategy') or {}),
        'synonyms': list(meta.get('synonyms') or []),
    }


def _chunk(metric_id, *, index_id=INDEX_ID, roles=None, source_type='authoritative'):
    return {
        'chunk_id': f'chk-{metric_id}',
        'doc_id': f'catalog-{metric_id}',
        'path': 'metrics/m1.yaml',
        'paragraph': f'catalog-{metric_id}:p1:text-chars0-100',
        'index_id': index_id,
        'status': 'current',
        'source_type': source_type,
        'metric': metric_id,
        'roles': roles,
        'facts': _facts(metric_id),
    }


def _retriever(metrics):
    def _fetch(query, principal, k=10, include_diagnostics=False):
        return {
            'status': 'ok',
            'index_id': INDEX_ID,
            'degraded': [],
            'rerank': None,
            'chunks': [_chunk(m) for m in metrics],
        }
    return _fetch


def _diag(response):
    return scorer.extract_knowledge_diag(response.get('trace'))


def _assert_no_sql_statement(text):
    lowered = str(text).casefold()
    for token in _SQL_STATEMENT_TOKENS:
        assert token not in lowered, f'unexpected SQL fragment {token!r} in answer'


# --------------------------------------------------------------------------- L-A


def test_l_a_renders_full_catalog_metadata_without_sql_statements():
    principal = Principal('u-fin', 'finance')
    response = answer.explain(
        '播放量（play_count）的定义、过滤条件和去重主键是什么？',
        principal,
        retriever=_retriever(['play_count']),
    )

    assert response['behavior'] == 'answer'
    text = response['answer']
    assert '口径要素：' in text
    # source table: business name plus physical table only as a parenthetical
    assert '用户行为事件表（dwd_activity）' in text
    # dedupe key derived from catalog entity_key, gated by column visibility
    assert '去重主键 event_id' in text
    # time additivity rendered as the raw structural token
    assert '时间可加性 additive' in text
    assert '最大扫描天数 93 天' in text
    assert '成熟延迟 0 天' in text
    assert "固有过滤条件 event_type = 'play'" in text
    assert '计算式 分子 COUNT(event_id)' in text
    _assert_no_sql_statement(text)


def test_l_a_renders_observation_window_and_empty_maturity_for_retention():
    principal = Principal('u-admin', 'admin')
    response = answer.explain(
        '次日留存率（retention_d1）的观察窗口和成熟延迟是什么？',
        principal,
        retriever=_retriever(['retention_d1']),
    )

    assert response['behavior'] == 'answer'
    text = response['answer']
    assert '观察窗口 2 天' in text
    assert '成熟延迟 1 天' in text
    assert '用户安装表（dwd_users）' in text
    assert '用户行为事件表（dwd_activity）' in text
    _assert_no_sql_statement(text)


def test_l_a_zero_maturity_is_explicit_instead_of_silent():
    principal = Principal('u-content', 'content')
    response = answer.explain(
        '日活跃用户存在未成熟返回 NULL 的规则吗？它的成熟延迟天数是多少？',
        principal,
        retriever=_retriever(['dau']),
    )

    assert response['behavior'] == 'answer'
    assert '成熟延迟 0 天' in response['answer']
    assert '最大扫描天数 93 天' in response['answer']


def test_l_a_denied_table_is_dropped_entirely(monkeypatch):
    """Authorized metric + invisible source table must render no table/column detail."""
    principal = Principal('u-ads', 'ads')
    allowed = {k: v for k, v in visible_tables(principal).items() if k != 'dwd_spend'}
    monkeypatch.setattr(lineage, 'visible_tables', lambda _p: allowed)

    response = answer.explain(
        '投流消耗（ad_spend）的定义和源表是什么？',
        principal,
        retriever=_retriever(['ad_spend']),
    )

    assert response['behavior'] == 'answer'
    text = response['answer']
    assert 'dwd_spend' not in text
    assert '广告投放消耗表' not in text
    assert '口径要素：' not in text


def test_l_a_unauthorized_metric_refuses_without_leaking_new_fields():
    principal = Principal('u-content', 'content')
    response = answer.explain(
        '投流消耗（ad_spend）的完整定义和源表是什么？',
        principal,
        retriever=_retriever(['ad_spend']),
    )

    assert response['behavior'] == 'refuse'
    assert response['citations'] == []
    diag = _diag(response)
    assert diag['reason_code'] == 'METRIC_UNAUTHORIZED'
    text = response['answer']
    for leaked in ('ad_spend', 'dwd_spend', '投放计划日期消耗', '口径要素'):
        assert leaked not in text


# --------------------------------------------------------------------------- L-B


def test_l_b_partial_coverage_answers_authorized_metric_and_declares_gap():
    principal = Principal('u-fin', 'finance')
    response = answer.explain(
        '付费用户数和退款额的口径分别是什么？',
        principal,
        retriever=_retriever(['pay_users']),
    )

    assert response['behavior'] == 'answer'
    text = response['answer']
    assert '付费用户数' in text
    assert '本次未检索到 refund_amount 的授权口径' in text
    assert len(response['citations']) == 1
    assert 'partial_coverage:refund_amount' in response['degraded']

    diag = _diag(response)
    assert diag['reason_code'] == 'INCOMPLETE_COVERAGE'
    assert diag['requested_metrics'] == ['pay_users', 'refund_amount']
    contract, _ = scorer.load_trace_contract()
    check = scorer.validate_knowledge_diag(response['trace'], contract)
    assert check['valid'] is True


def test_l_b_partial_coverage_keeps_trace_contract_and_no_refusal_text():
    principal = Principal('u-fin', 'finance')
    response = answer.explain(
        '净收入口径和退款额口径分别是什么？',
        principal,
        retriever=_retriever(['net_pay_revenue']),
    )

    assert response['behavior'] == 'answer'
    assert '知识库中没有相关说明。' not in response['answer']
    assert '本次未检索到 refund_amount 的授权口径' in response['answer']
    assert response['definitions'].keys() == {'net_pay_revenue'}
    _assert_no_sql_statement(response['answer'])


def test_l_b_partial_coverage_never_fires_for_overflowing_requests():
    """E4-D2 bound: past `_PARTIAL_COVERAGE_MAX_METRICS` the conservative refusal stays.

    This keeps the E1b invariant "overflow with partial evidence leaves no citations"
    intact, so L-B narrows rather than replaces the safety posture.
    """
    principal = Principal('u-fin', 'finance')
    response = answer.explain(
        '日活、新增用户和退款额的口径分别是什么？',
        principal,
        retriever=_retriever(['dau', 'new_users']),
    )

    diag = _diag(response)
    assert diag['reason_code'] == 'INCOMPLETE_COVERAGE'
    assert len(diag['requested_metrics']) > answer._PARTIAL_COVERAGE_MAX_METRICS
    assert response['behavior'] == 'refuse'
    assert response['citations'] == []
    assert response['definitions'] == {}
    assert not any(str(d).startswith('partial_coverage') for d in (response['degraded'] or []))


# --------------------------------------------------------------------------- L-C

def test_l_c_short_alias_hijack_is_arbitrated_to_total_amount_metric():
    principal = Principal('u-fin', 'finance')
    response = answer.explain(
        '统计成功付过钱的总流水时，后来发生退款的订单要不要保留？',
        principal,
        retriever=_retriever(['arppu', 'pay_users', 'net_pay_revenue', 'refund_amount', 'gross_pay']),
    )

    diag = _diag(response)
    assert diag['resolution_method'] == 'retrieval_arbitrated'
    assert diag['requested_metrics'] == ['gross_pay']
    assert response['behavior'] == 'answer'
    assert '付费总额' in response['answer']


def test_l_c_per_user_intent_selects_per_user_metric():
    principal = Principal('u-fin', 'finance')
    response = answer.explain(
        '平均每个付过费的用户贡献了多少未扣退款的支付金额？',
        principal,
        retriever=_retriever(['gross_pay', 'net_pay_revenue', 'arppu', 'refund_amount']),
    )

    diag = _diag(response)
    assert diag['requested_metrics'] == ['arppu']
    assert diag['resolution_method'] == 'retrieval_arbitrated'


def test_l_c_predicate_head_alias_is_never_arbitrated():
    """'解锁' heads the predicate, so the parsed metric must survive untouched."""
    principal = Principal('u-admin', 'admin')
    response = answer.explain(
        '在同一查询窗口内，看过剧的用户中有多少比例进一步解锁了剧集？',
        principal,
        retriever=_retriever(['pay_rate', 'unlock_rate', 'dau']),
    )

    diag = _diag(response)
    assert diag['requested_metrics'] == ['unlock_rate']
    assert diag['resolution_method'] != 'retrieval_arbitrated'
    assert '解锁转化率' in response['answer']


def test_l_c_explicit_catalog_name_is_never_arbitrated():
    """An explicit long label must never be overridden by retrieval."""
    principal = Principal('u-fin', 'finance')
    response = answer.explain(
        '付费总额（gross_pay）的口径和源表是什么？',
        principal,
        retriever=_retriever(['net_pay_revenue', 'gross_pay']),
    )

    diag = _diag(response)
    assert diag['requested_metrics'] == ['gross_pay']
    assert diag['resolution_method'] == 'exact_catalog'


@pytest.mark.parametrize('role', ['content', 'ads', 'finance', 'admin'])
def test_l_a_rendering_never_emits_denied_tables(role):
    """Every rendered physical table must belong to visible_tables(principal)."""
    from agent.auth import ROLE_POLICY

    principal = Principal(f'u-{role}', role)
    visible = set(visible_tables(principal))
    for metric_id in sorted(ROLE_POLICY[role]['metrics']):
        block = answer._catalog_measure_block(metric_id, principal)
        meta = catalog[metric_id]
        rendered_sources = {
            part['source']
            for part in [meta.get('numerator'), meta.get('denominator'), *(meta.get('components') or [])]
            if isinstance(part, dict) and part.get('source')
        }
        for source in rendered_sources:
            if source not in visible:
                assert source not in block, (role, metric_id, source)
        assert 'select ' not in block.casefold()
        json.dumps(block, ensure_ascii=False)
