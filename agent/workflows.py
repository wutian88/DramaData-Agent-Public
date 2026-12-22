"""Registered read-only data workflows reusing catalog, plan validation, and snapshots."""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from datetime import date
from typing import Callable
from functools import partial

from agent.auth import allowed_metric, policy_version
from agent.data_checks import format_check_message, format_warning_note, is_true_zero, run_data_check
from agent.planner.execution import SemanticPlan, execute_metric
from metrics.catalog import catalog, catalog_version, query_constraints, result_type
from metrics.sql import metric_sql

_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _parse_iso_date(value: object) -> date | None:
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _snapshot_meta(status: dict | None) -> dict:
    snap = status or {}
    return {
        'version': snap.get('version'),
        'batch_id': snap.get('batch_id'),
        'data_as_of': snap.get('data_as_of'),
        'storage': snap.get('storage'),
    }


def _run_catalog_workflow(
    metric: str,
    principal,
    warehouse,
    *,
    start: str | None,
    end: str | None,
    dimension: str | None = None,
    timeout_seconds: float | None = None,
    deadline_seconds: float | None = None,
) -> dict:
    """Execute a server-registered metric against the active snapshot."""
    trace: list[dict] = []
    params = {'start': start, 'end': end, 'dimension': dimension}
    snap_meta = _snapshot_meta(warehouse.status() if warehouse is not None else None)
    asof = snap_meta.get('data_as_of')

    def build_result(status: str, *, error_category: str | None = None, rows=None, sql=None, **extra) -> dict:
        out = {
            'workflow': f'{metric}_query',
            'metric': metric,
            'status': status,
            'error_category': error_category,
            'rows': rows if rows is not None else [],
            'sql': sql,
            'snapshot': snap_meta,
            'params': params,
            'result_type': result_type(metric),
            'dimension_semantics': catalog[metric]['dimension_semantics'],
            'catalog_version': catalog_version(),
            'policy_version': policy_version(),
            'trace': trace,
        }
        out.update(extra)
        return out

    # Pre-execution RBAC check before parameter inspection or warehouse access.
    if not allowed_metric(principal, metric):
        trace.append({'step': 'workflow_rbac', 'accepted': False, 'metric': metric})
        return build_result('unauthorized', error_category='metric_not_authorized')

    if not asof or not snap_meta.get('version'):
        trace.append({'step': 'workflow_snapshot', 'accepted': False, 'reason': 'no_published_data'})
        return build_result('execution_error', error_category='no_published_data')

    # Pre-execution parameter validation: zero warehouse queries on invalid params.
    start_date = _parse_iso_date(start)
    end_date = _parse_iso_date(end)
    asof_date = _parse_iso_date(asof)
    if start_date is None or end_date is None or asof_date is None:
        trace.append({'step': 'workflow_validation', 'accepted': False, 'reason': 'missing_or_invalid_date'})
        return build_result('invalid_params', error_category='missing_or_invalid_date')

    max_days = query_constraints(metric)['max_query_days']
    if start_date > end_date or end_date > asof_date or (end_date - start_date).days + 1 > max_days:
        trace.append({'step': 'workflow_validation', 'accepted': False, 'reason': 'invalid_date_window'})
        return build_result('invalid_params', error_category='invalid_date_window')

    allowed_dims = catalog[metric]['dimensions_allowed']
    if dimension is not None and dimension not in allowed_dims:
        trace.append({'step': 'workflow_validation', 'accepted': False, 'reason': 'unsupported_dimension'})
        return build_result('invalid_params', error_category='unsupported_dimension')

    trace.append({'step': 'workflow_validation', 'accepted': True, 'params': params})

    data_check = run_data_check(warehouse, metric, start, end, pipeline='single_routed', expected_as_of=asof)
    trace.append({'step': 'data_check', 'status': data_check['status'], 'warning_count': len(data_check['quality_warnings'])})
    if data_check['status'] in ('quality_failed', 'missing_partition', 'delayed'):
        return build_result(
            data_check['status'],
            error_category=data_check['status'],
            data_check=data_check,
            message=format_check_message(data_check),
        )

    whole_deadline = (
        float(os.getenv('SQL_REPAIR_DEADLINE_SECONDS', '90'))
        if deadline_seconds is None
        else float(deadline_seconds)
    )
    runtime = (
        float(os.getenv('QUERY_TIMEOUT_SECONDS', '30' if getattr(warehouse, 'storage', None) == 'hdfs' else '10'))
        if timeout_seconds is None
        else float(timeout_seconds)
    )
    if not math.isfinite(whole_deadline) or not math.isfinite(runtime) or whole_deadline <= 0 or runtime <= 0:
        trace.append({'step': 'workflow_budget', 'accepted': False, 'reason': 'invalid_query_budget'})
        return build_result('execution_error', error_category='invalid_query_budget')

    try:
        sql = metric_sql(metric, start, end, dimension, asof)
        frozen = SemanticPlan(metric, start, end, dimension, asof)
        rows, safe_sql = execute_metric(
            sql,
            frozen,
            principal,
            warehouse,
            trace,
            budget=0,
            deadline_seconds=whole_deadline,
            query_timeout=min(runtime, whole_deadline),
        )
    except Exception as exc:
        trace.append(
            {
                'step': 'workflow_error',
                'error': type(exc).__name__,
                'reason': str(exc) if getattr(principal, 'role', None) == 'admin' else 'Workflow execution failed',
            }
        )
        return build_result('execution_error', error_category='execution_error')

    is_empty = (len(rows) == 0) or all(r.get('value') is None for r in rows)
    status = 'empty' if is_empty else 'ok'
    trace.append({'step': 'workflow_complete', 'status': status, 'row_count': len(rows)})
    extra = {'rows': rows, 'sql': safe_sql}
    if is_true_zero(rows, data_check):
        extra['data_check'] = 'true_zero'
    if data_check['quality_warnings']:
        extra['data_quality_warnings'] = data_check['quality_warnings']
        extra['warning_note'] = format_warning_note(data_check)
    return build_result(status, **extra)


@dataclass(frozen=True)
class WorkflowSpec:
    name: str
    metric: str
    runner: Callable


class WorkflowRegistry:
    """Registry of approved read-only deterministic data workflows."""

    def __init__(self) -> None:
        self._by_metric: dict[str, WorkflowSpec] = {}

    def register(self, spec: WorkflowSpec) -> None:
        self._by_metric[spec.metric] = spec

    def is_registered(self, metric: str | None) -> bool:
        return bool(metric and metric in self._by_metric)

    def get(self, metric: str | None) -> WorkflowSpec | None:
        return self._by_metric.get(metric) if metric else None

    def metrics(self) -> list[str]:
        return sorted(self._by_metric)

    def execute(self, metric: str, principal, warehouse, **kwargs) -> dict:
        spec = self.get(metric)
        if spec is None:
            raise KeyError(f'Unregistered workflow metric: {metric!r}')
        return spec.runner(principal, warehouse, **kwargs)


run_dau_workflow = partial(_run_catalog_workflow, 'dau')


def default_registry(*, comparison: bool = False) -> WorkflowRegistry:
    """Create the default workflow registry with read-only DAU query support."""
    registry = WorkflowRegistry()
    registry.register(WorkflowSpec(name='dau_query', metric='dau', runner=run_dau_workflow))
    if comparison:
        for metric in ('new_users', 'retention_d1'):
            registry.register(WorkflowSpec(name=f'{metric}_query', metric=metric,
                                           runner=partial(_run_catalog_workflow, metric)))
    return registry
