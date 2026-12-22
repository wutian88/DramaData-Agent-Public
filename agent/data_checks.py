"""Shared post-RBAC data freshness and quality check helpers."""
from __future__ import annotations

from contextlib import contextmanager
import contextvars

from agent import observability as obs

_PIPELINE_OVERRIDE = contextvars.ContextVar('dramadata_data_check_pipeline', default=None)


@contextmanager
def use_data_check_pipeline(pipeline):
    token = _PIPELINE_OVERRIDE.set(pipeline)
    try:
        yield
    finally:
        _PIPELINE_OVERRIDE.reset(token)

_OK_DEFAULT = {
    'status': 'ok',
    'stale_tables': {},
    'missing_partitions': {},
    'failed_rules': [],
    'latest_build_failed': False,
    'quality_warnings': [],
}


def run_data_check(warehouse, metric_id, start, end, *, pipeline, expected_as_of=None):
    pipeline = _PIPELINE_OVERRIDE.get() or pipeline
    inspector = getattr(warehouse, 'inspect_freshness_and_quality', None)
    if inspector is None:
        if getattr(warehouse, '_test_skip_data_check', False):
            obs.record_data_check(pipeline, 'ok', metric=metric_id, warning_count=0)
            return dict(_OK_DEFAULT)
        obs.record_data_check(pipeline, 'quality_failed', metric=metric_id, warning_count=0)
        return {
            'status': 'quality_failed',
            'reason': 'unverified_snapshot',
            'stale_tables': {},
            'missing_partitions': {},
            'failed_rules': ['unverified_snapshot'],
            'latest_build_failed': False,
            'quality_warnings': [],
        }
    check = inspector(metric_id, start, end, expected_as_of=expected_as_of)
    status = check.get('status', 'ok')
    warnings = check.get('quality_warnings') or []
    metric_status = 'quality_warning' if status == 'ok' and warnings else status
    obs.record_data_check(pipeline, metric_status, metric=metric_id, warning_count=len(warnings))
    return check


def format_check_message(check):
    status = check.get('status')
    if status == 'quality_failed':
        return '数据质量校验未通过，暂无法提供该指标结果，请联系管理员核查发布批次。'
    if status == 'missing_partition':
        tables = '、'.join(sorted(check.get('missing_partitions') or {}))
        return f'所选日期范围存在缺失分区（{tables}），不能按 0 值处理，请核查分区发布或调整日期范围。'
    if status == 'delayed':
        stale = check.get('stale_tables') or {}
        max_dt = min(stale.values()) if stale else '未知'
        return f'依赖数据尚未更新至所选截至日（最新可用日期：{max_dt}），暂不返回不完整汇总，请稍后重试或明确指定截至 {max_dt}。'
    return ''


def format_warning_note(check):
    warnings = check.get('quality_warnings') or []
    if not warnings:
        return ''
    rules = '、'.join(sorted({w['rule'] for w in warnings if w.get('rule')}))
    return f'（数据质量提示：{rules}）' if rules else ''


def is_true_zero(rows, check):
    if check.get('status') != 'ok' or check.get('has_pre_batch_dates') or not rows:
        return False
    values = [r.get('value') for r in rows]
    return all(v is not None for v in values) and all(float(v) == 0.0 for v in values)
