"""T4-1B on-demand, triple-gated business-description lineage rendering.

Strictly follows T4_1B_triggers_frozen.json (no single-char '表' match), enforces
metric + table + column RBAC via agent.auth, never outputs SQL snippets, and
returns '' identically when lineage is unauthorized (Q) or absent (R).
"""
from __future__ import annotations

import re
import unicodedata

from agent.auth import TABLE_COLUMNS, allowed_metric, visible_tables
from metrics.catalog import catalog

# Mirrors T4_1B_triggers_v1.1.json (ASCII boundary for sql; includes E4 '源表').
CHINESE_LINEAGE_TRIGGERS: tuple[str, ...] = (
    '来源表',
    '源表',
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
)

_SQL_TRIGGER_RE = re.compile(r'(?<![a-z0-9_])sql(?![a-z0-9_])')
_IDENT_RE = re.compile(r'\b[a-z_][a-z0-9_]*\b')
_SQL_KEYWORDS = frozenset({
    'sum', 'count', 'avg', 'min', 'max', 'distinct', 'case', 'when', 'then',
    'else', 'end', 'and', 'or', 'not', 'in', 'is', 'null', 'as', 'where',
    'select', 'from', 'coalesce', 'nullif', 'cast', 'float', 'int', 'numeric',
})
_ALL_KNOWN_COLUMNS = frozenset(col for cols in TABLE_COLUMNS.values() for col in cols)

TABLE_BUSINESS_NAMES: dict[str, str] = {
    'dwd_users': '用户安装表',
    'dwd_activity': '用户行为事件表',
    'dwd_orders': '订单支付表',
    'dwd_refunds': '退款记录表',
    'dwd_ad_revenue': '广告变现表',
    'dwd_spend': '广告投放消耗表',
}


def matches_lineage_trigger(query: str) -> bool:
    """Return True iff normalized query matches a frozen explicit lineage trigger."""
    if not isinstance(query, str) or not query:
        return False
    norm = unicodedata.normalize('NFKC', query).casefold()
    if any(trigger in norm for trigger in CHINESE_LINEAGE_TRIGGERS):
        return True
    return bool(_SQL_TRIGGER_RE.search(norm))


def _extract_referenced_columns(expr_or_filter: str, table_name: str) -> set[str]:
    if not isinstance(expr_or_filter, str) or not expr_or_filter.strip():
        return set()
    # Strip single-quoted SQL string literals before scanning identifiers.
    stripped = re.sub(r"'[^']*'", ' ', expr_or_filter).casefold()
    tokens = {tok for tok in _IDENT_RE.findall(stripped) if tok not in _SQL_KEYWORDS}
    known_for_table = TABLE_COLUMNS.get(table_name)
    if known_for_table is not None:
        return tokens & (known_for_table | _ALL_KNOWN_COLUMNS)
    return tokens


def render_lineage_business_desc(
    query: str,
    metric_id: str,
    principal,
    metric_catalog=None,
    *,
    table_visibility_fn=None,
) -> str:
    """Render business-Chinese source table names under metric+table+column RBAC.

    Returns '' when not triggered, when lineage is absent (R), or when all
    lineage tables/columns are unauthorized (Q), ensuring Q == R byte-for-byte.
    """
    if not matches_lineage_trigger(query):
        return ''
    if not metric_id or not allowed_metric(principal, metric_id):
        return ''

    active_catalog = catalog if metric_catalog is None else metric_catalog
    meta = active_catalog.get(metric_id)
    if not isinstance(meta, dict):
        return ''

    vt_fn = visible_tables if table_visibility_fn is None else table_visibility_fn
    allowed_tables = vt_fn(principal)
    if not isinstance(allowed_tables, dict) or not allowed_tables:
        return ''

    strategy = meta.get('strategy') if isinstance(meta.get('strategy'), dict) else {}
    date_col = strategy.get('date_column')
    filters = meta.get('filters') if isinstance(meta.get('filters'), list) else []

    safe_business_names: list[str] = []
    seen_tables: set[str] = set()

    for part_name in ('numerator', 'denominator'):
        part = meta.get(part_name)
        if not isinstance(part, dict):
            continue
        src = part.get('source')
        if not isinstance(src, str) or not src.strip():
            continue
        src = src.strip()
        if src not in allowed_tables:
            continue
        allowed_cols = allowed_tables[src]

        # Column-level RBAC on expression (and date_column / filters for primary source).
        ref_cols = _extract_referenced_columns(str(part.get('expr') or ''), src)
        if part_name == 'numerator' and isinstance(date_col, str) and date_col.strip():
            ref_cols |= _extract_referenced_columns(date_col, src)
        if not ref_cols.issubset(allowed_cols):
            continue

        if part_name == 'numerator' and filters:
            # Every referenced filter column must also be authorized; otherwise drop this lineage item.
            filter_cols: set[str] = set()
            for flt in filters:
                filter_cols |= _extract_referenced_columns(str(flt), src)
            if not filter_cols.issubset(allowed_cols):
                continue

        business_name = TABLE_BUSINESS_NAMES.get(src)
        if not business_name:
            continue
        if src not in seen_tables:
            seen_tables.add(src)
            safe_business_names.append(business_name)

    if not safe_business_names:
        return ''
    return f"数据来源涉及：{'、'.join(safe_business_names)}。"
