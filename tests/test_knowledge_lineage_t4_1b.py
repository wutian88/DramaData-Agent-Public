"""Deterministic unit and RBAC tests for T4-1B on-demand lineage rendering."""
from __future__ import annotations

import re

import pytest

from agent.auth import ROLE_POLICY, TABLE_COLUMNS, Principal, visible_tables
from agent.knowledge import answer
from agent.knowledge import lineage
from metrics.catalog import catalog


def _make_retriever(metric_id: str, display_name: str = '合成指标'):
    def _fetch(query, principal, k=10, include_diagnostics=False):
        return {
            'status': 'ok',
            'index_id': 'idx-t4-1b',
            'degraded': [],
            'rerank': None,
            'chunks': [
                {
                    'chunk_id': f'chk-{metric_id}',
                    'path': 'metrics/m1.yaml',
                    'paragraph': 1,
                    'index_id': 'idx-t4-1b',
                    'status': 'current',
                    'source_type': 'authoritative',
                    'metric': metric_id,
                    'roles': None,
                    'facts': {
                        'display_name': display_name,
                        'definition': '统计有效业务指标',
                        'caveats': '口径以日汇总为准',
                        'query_constraints': {'max_query_days': 92, 'maturity_lag_days': 0},
                        'strategy': {'kind': 'aggregate'},
                    },
                }
            ],
        }
    return _fetch


@pytest.mark.parametrize(
    'word',
    ['表现', '代表', '表明', '报表', '表格', '表述', '代表性', '表示'],
)
def test_non_trigger_words_do_not_trigger_lineage(word):
    assert lineage.matches_lineage_trigger(f'日活的{word}怎么看？') is False
    assert lineage.matches_lineage_trigger(f'请解释{word}口径') is False


def test_non_table_source_phrasing_does_not_trigger():
    assert lineage.matches_lineage_trigger('净收入的收入来源构成是什么？') is False
    assert lineage.matches_lineage_trigger('新增用户的流量来源怎么看？') is False


@pytest.mark.parametrize(
    'trigger',
    [
        '来源表',
        '所在表',
        '数据表',
        '哪张表',
        '哪些表',
        '用了哪些表',
        '涉及哪些表',
        '数据来源',
        '过滤条件',
        '口径来源',
        '字段来源',
        'sql',
        'SQL',
        'ＳＱＬ',  # full-width NFKC normalization
    ],
)
def test_frozen_triggers_match(trigger):
    assert lineage.matches_lineage_trigger(f'日活的{trigger}是什么？') is True


@pytest.mark.parametrize('role', ['content', 'ads', 'finance', 'admin'])
@pytest.mark.parametrize('table_name', sorted(TABLE_COLUMNS.keys()))
def test_q_equals_r_byte_for_byte_across_all_roles_and_tables(monkeypatch, role, table_name):
    """Scenario Q (all lineage unauthorized) must equal Scenario R (no lineage) verbatim."""
    principal = Principal(f'u-{role}', role)
    auth_metric = sorted(ROLE_POLICY[role]['metrics'])[0]
    sample_col = sorted(TABLE_COLUMNS[table_name])[0]
    display_name = catalog[auth_metric]['display_name']

    cat_q = {
        auth_metric: {
            'name': auth_metric,
            'display_name': display_name,
            'synonyms': [],
            'numerator': {'source': table_name, 'expr': f'COUNT({sample_col})'},
            'denominator': {'source': table_name, 'expr': f'SUM({sample_col})'},
            'filters': [f"{sample_col} IS NOT NULL"],
            'strategy': {'kind': 'aggregate'},
        }
    }
    cat_r = {
        auth_metric: {
            'name': auth_metric,
            'display_name': display_name,
            'synonyms': [],
            'numerator': None,
            'denominator': None,
            'filters': [],
            'strategy': {'kind': 'aggregate'},
        }
    }

    retriever = _make_retriever(auth_metric, display_name)

    for q in (f'{display_name}的来源表是什么？', f'{display_name}怎么算？'):
        # Scenario Q: table & column completely invisible
        monkeypatch.setattr(answer, 'catalog', cat_q)
        monkeypatch.setattr(lineage, 'visible_tables', lambda _p: {})
        res_q = answer.explain(q, principal, retriever=retriever)

        # Scenario R: metric has no lineage fields at all
        monkeypatch.setattr(answer, 'catalog', cat_r)
        monkeypatch.setattr(lineage, 'visible_tables', visible_tables)
        res_r = answer.explain(q, principal, retriever=retriever)

        assert res_q['behavior'] == 'answer'
        assert res_q['answer'] == res_r['answer']
        assert res_q['trace'] == res_r['trace']
        assert '数据来源涉及：' not in res_q['answer']
        assert table_name not in res_q['answer']


def test_scenario_p_renders_business_name_and_no_sql_statement():
    principal = Principal('u-fin', 'finance')
    display_name = catalog['play_count']['display_name']
    retriever = _make_retriever('play_count', display_name)
    res = answer.explain(f'{display_name}的来源表和过滤条件是什么？', principal, retriever=retriever)
    assert res['behavior'] == 'answer'
    assert '数据来源涉及：用户行为事件表。' in res['answer']
    # E4-D1 (docs/decisions.md): authorized catalog metadata may now be rendered,
    # including the metric's own physical source table and a single filter predicate.
    # What stays forbidden is any executable SQL statement fragment.
    for forbidden in ('select ', ' from ', ' join ', 'group by', 'where ', '`'):
        assert forbidden not in res['answer'].casefold()


def test_column_level_rbac_drops_description_without_generalizing(monkeypatch):
    """When table is visible but a referenced column is unauthorized, drop completely (Q == R)."""
    principal = Principal('u-ads', 'ads')
    # For 'ads', dwd_orders is visible, but 'order_id' is NOT in visible_tables(ads)['dwd_orders'].
    assert 'dwd_orders' in visible_tables(principal)
    assert 'order_id' not in visible_tables(principal)['dwd_orders']

    cat_col_denied = {
        'roas_d7': {
            'name': 'roas_d7',
            'display_name': catalog['roas_d7']['display_name'],
            'synonyms': [],
            'numerator': {'source': 'dwd_orders', 'expr': 'COUNT(DISTINCT order_id)'},
            'denominator': None,
            'filters': ["order_id IS NOT NULL"],
            'strategy': {'kind': 'aggregate'},
        }
    }
    cat_r = {
        'roas_d7': {
            'name': 'roas_d7',
            'display_name': catalog['roas_d7']['display_name'],
            'synonyms': [],
            'numerator': None,
            'denominator': None,
            'filters': [],
            'strategy': {'kind': 'aggregate'},
        }
    }
    retriever = _make_retriever('roas_d7', catalog['roas_d7']['display_name'])
    q = f"{catalog['roas_d7']['display_name']}的字段来源和来源表是什么？"

    monkeypatch.setattr(answer, 'catalog', cat_col_denied)
    res_q_col = answer.explain(q, principal, retriever=retriever)

    monkeypatch.setattr(answer, 'catalog', cat_r)
    res_r = answer.explain(q, principal, retriever=retriever)

    assert res_q_col['answer'] == res_r['answer']
    assert res_q_col['trace'] == res_r['trace']
    assert '订单支付表' not in res_q_col['answer']
    assert 'order_id' not in res_q_col['answer']


def test_followup_and_nonfollowup_paths_consistent_under_q_and_r(monkeypatch):
    principal = Principal('u-content', 'content')
    display_name = catalog['dau']['display_name']
    cat_q = {
        'dau': {
            'name': 'dau',
            'display_name': display_name,
            'synonyms': [],
            'numerator': {'source': 'dwd_activity', 'expr': 'COUNT(DISTINCT user_id)'},
            'denominator': None,
            'filters': [],
            'strategy': {'kind': 'aggregate'},
        }
    }
    cat_r = {
        'dau': {
            'name': 'dau',
            'display_name': display_name,
            'synonyms': [],
            'numerator': None,
            'denominator': None,
            'filters': [],
            'strategy': {'kind': 'aggregate'},
        }
    }
    retriever = _make_retriever('dau', display_name)

    monkeypatch.setattr(lineage, 'visible_tables', lambda _p: {})
    monkeypatch.setattr(answer, 'catalog', cat_q)
    q_follow = answer.explain(f'{display_name}的数据来源是什么？', principal, retriever=retriever)['answer']
    q_plain = answer.explain(f'{display_name}怎么算？', principal, retriever=retriever)['answer']

    monkeypatch.setattr(lineage, 'visible_tables', visible_tables)
    monkeypatch.setattr(answer, 'catalog', cat_r)
    r_follow = answer.explain(f'{display_name}的数据来源是什么？', principal, retriever=retriever)['answer']
    r_plain = answer.explain(f'{display_name}怎么算？', principal, retriever=retriever)['answer']

    assert q_follow == r_follow == q_plain == r_plain
    assert not re.search(r'\s{2,}', q_follow)


def _exhaustive_role_metric_column_cases():
    """Enumerate every (role, metric_id, part_name, table_name, col_name) across ROLE_POLICY and m1.yaml."""
    cases = []
    for role in ('content', 'ads', 'finance', 'admin'):
        for metric_id in sorted(ROLE_POLICY[role]['metrics']):
            meta = catalog[metric_id]
            strategy = meta.get('strategy') if isinstance(meta.get('strategy'), dict) else {}
            date_col = strategy.get('date_column')
            filters = meta.get('filters') if isinstance(meta.get('filters'), list) else []
            for part_name in ('numerator', 'denominator'):
                part = meta.get(part_name)
                if not isinstance(part, dict) or not part.get('source'):
                    continue
                src = str(part['source']).strip()
                cols = set(lineage._extract_referenced_columns(str(part.get('expr') or ''), src))
                if part_name == 'numerator' and isinstance(date_col, str) and date_col.strip():
                    cols |= set(lineage._extract_referenced_columns(date_col, src))
                if part_name == 'numerator' and filters:
                    for flt in filters:
                        cols |= set(lineage._extract_referenced_columns(str(flt), src))
                for col in sorted(cols):
                    cases.append((role, metric_id, part_name, src, col))
    return cases


EXHAUSTIVE_COLUMN_CASES = _exhaustive_role_metric_column_cases()


def test_exhaustive_column_level_q_equals_r_across_all_roles_metrics_and_columns(monkeypatch):
    """Exhaustively verify every (role, metric, part, table, column) combination in m1.yaml."""
    assert len(EXHAUSTIVE_COLUMN_CASES) > 0
    total_checked = 0
    for role, metric_id, part_name, table_name, col_name in EXHAUSTIVE_COLUMN_CASES:
        principal = Principal(f'exh-{role}', role)
        display_name = catalog[metric_id]['display_name']
        orig_meta = catalog[metric_id]
        part_dict = orig_meta[part_name]
        # Isolate the single (part_name, table_name) under test so removing col_name makes all lineage invisible.
        cat_single = {
            metric_id: {
                'name': metric_id,
                'display_name': display_name,
                'synonyms': [],
                'numerator': dict(part_dict) if part_name == 'numerator' else None,
                'denominator': dict(part_dict) if part_name == 'denominator' else None,
                'filters': list(orig_meta.get('filters') or []) if part_name == 'numerator' else [],
                'strategy': dict(orig_meta.get('strategy') or {}),
            }
        }
        cat_r = {
            metric_id: {
                'name': metric_id,
                'display_name': display_name,
                'synonyms': [],
                'numerator': None,
                'denominator': None,
                'filters': [],
                'strategy': dict(orig_meta.get('strategy') or {}),
            }
        }
        retriever = _make_retriever(metric_id, display_name)
        q = f'{display_name}的来源表和字段来源是什么？'

        # 1) Column-invisible permission (table visible, target column stripped) -> must equal R byte-for-byte.
        full_cols = set(TABLE_COLUMNS[table_name])
        stripped_vt = {table_name: frozenset(full_cols - {col_name})}
        monkeypatch.setattr(answer, 'catalog', cat_single)
        monkeypatch.setattr(lineage, 'visible_tables', lambda _p, _vt=stripped_vt: _vt)
        res_invis = answer.explain(q, principal, retriever=retriever)

        monkeypatch.setattr(answer, 'catalog', cat_r)
        monkeypatch.setattr(lineage, 'visible_tables', lambda _p, _vt=stripped_vt: _vt)
        res_r = answer.explain(q, principal, retriever=retriever)

        assert res_invis['behavior'] == 'answer'
        assert res_invis['answer'] == res_r['answer'], (role, metric_id, part_name, table_name, col_name)
        assert res_invis['trace'] == res_r['trace'], (role, metric_id, part_name, table_name, col_name)
        assert '数据来源涉及：' not in res_invis['answer']

        # 2) Column-visible permission (table + all its columns visible) -> renders business Chinese table name.
        full_vt = {table_name: frozenset(full_cols)}
        monkeypatch.setattr(answer, 'catalog', cat_single)
        monkeypatch.setattr(lineage, 'visible_tables', lambda _p, _vt=full_vt: _vt)
        res_vis = answer.explain(q, principal, retriever=retriever)
        assert res_vis['behavior'] == 'answer'
        assert lineage.TABLE_BUSINESS_NAMES[table_name] in res_vis['answer']
        # E4-D1: the physical table may appear, but strictly as the parenthetical of
        # the business name, never as a standalone SQL source clause.
        assert f'（{table_name}）' in res_vis['answer']
        total_checked += 1

    assert total_checked == len(EXHAUSTIVE_COLUMN_CASES)


def test_lineage_triggers_match_config_file():
    """Task B: ensure lineage.CHINESE_LINEAGE_TRIGGERS stays aligned with T4_1B_triggers_v1.1.json."""
    import json
    from pathlib import Path

    cfg_path = Path(__file__).resolve().parents[1] / 'agent' / 'knowledge' / 'T4_1B_triggers_v1.1.json'
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    assert list(lineage.CHINESE_LINEAGE_TRIGGERS) == list(cfg['chinese_triggers'])
