"""Unified side-effect-free session history context authorization (E2-2C design v2)."""
from __future__ import annotations

from typing import Any

from agent.auth import allowed_metric, policy_version

SESSION_CONTEXT_FORBIDDEN_MESSAGE = '该历史会话当前不可用'
SESSION_CONTEXT_FORBIDDEN_CODE = 'SESSION_CONTEXT_FORBIDDEN'


class SessionContextForbiddenError(PermissionError):
    """Raised when persisted session context is unauthorized, drifted, or malformed (HTTP 403)."""


def _is_non_empty_trimmed_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _unwrap_session_plan(session: Any) -> tuple[bool, dict[str, Any] | None]:
    """Unwrap either a session row dict ({'plan': ...}) or a direct plan dict without trusting mixed keys."""
    if session is None:
        return True, None
    if not isinstance(session, dict):
        return False, None
    if len(session) == 0:
        return True, None
    if 'plan' in session:
        if not set(session.keys()).issubset({'id', 'owner', 'plan', 'updated'}):
            return False, None
        inner = session['plan']
        if inner is None:
            return True, None
        if not isinstance(inner, dict):
            return False, None
        if len(inner) == 0:
            return True, None
        return True, inner
    return True, session


def extract_session_metrics(previous: dict[str, Any]) -> set[str]:
    """Extract all metric identifiers carried by a historical session plan, failing closed on invalid types."""
    if not isinstance(previous, dict):
        raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)

    if 'plan' in previous and previous['plan'] is not None:
        raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)

    metrics: set[str] = set()

    for single_key in ('metric', 'metric_id'):
        if single_key in previous and previous[single_key] is not None:
            val = previous[single_key]
            if not _is_non_empty_trimmed_str(val):
                raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
            metrics.add(val)

    for list_key in ('metrics', 'conflict_metrics'):
        if list_key in previous and previous[list_key] is not None:
            items = previous[list_key]
            if not isinstance(items, (list, tuple, set)):
                raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
            for item in items:
                if not _is_non_empty_trimmed_str(item):
                    raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
                metrics.add(item)

    if 'definitions' in previous and previous['definitions'] is not None:
        defs = previous['definitions']
        if not isinstance(defs, dict):
            raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
        for key in defs:
            if not _is_non_empty_trimmed_str(key):
                raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
            metrics.add(key)

    if 'pair' in previous and previous['pair'] is not None:
        pair = previous['pair']
        if not isinstance(pair, dict):
            raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
        pair_metrics = pair.get('metrics')
        if pair_metrics is not None:
            if not isinstance(pair_metrics, (list, tuple, set)):
                raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
            for item in pair_metrics:
                if not _is_non_empty_trimmed_str(item):
                    raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
                metrics.add(item)

    return metrics


def validate_session_context(
    session: Any,
    principal,
    *,
    current_policy_version: str | None = None,
) -> dict[str, Any]:
    """Fail-closed validation of historical session context before retrieval, prompting, or LLM execution.

    Side-effect-free: performs no DB I/O, no mutation, no retrieval, and no model calls.
    Raises SessionContextForbiddenError (mapped to HTTP 403 SESSION_CONTEXT_FORBIDDEN) on any violation.
    """
    ok, previous = _unwrap_session_plan(session)
    if not ok:
        raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
    if previous is None:
        return {}

    # E2_2C_design_v2.md Sec 2.2: explicit key + type + non-empty check (replaces truthy short-circuit).
    if 'policy_version' not in previous:
        raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)
    pv = previous['policy_version']
    if not _is_non_empty_trimmed_str(pv):
        raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)

    expected_pv = policy_version() if current_policy_version is None else current_policy_version
    if pv != expected_pv:
        raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)

    metrics = extract_session_metrics(previous)
    for metric in metrics:
        if not allowed_metric(principal, metric):
            raise SessionContextForbiddenError(SESSION_CONTEXT_FORBIDDEN_MESSAGE)

    return dict(previous)
