"""Request correlation, structured logs, error codes and low-cardinality ops metrics.

No third-party dependency: metrics are rendered in Prometheus text format 0.0.4.
Labels are restricted to enumerated values (route template, method, status, outcome,
backend, operation); user, session, request and trace IDs never become labels.
"""
from __future__ import annotations

import bisect
import contextvars
import functools
import json
import logging
import math
import os
import re
import sys
import threading
import time
import uuid

LOGGER_NAME = 'dramadata.api'
_request_id = contextvars.ContextVar('dramadata_request_id', default=None)
_REQUEST_ID_RE = re.compile(r'^[0-9a-f]{32}$')

# --------------------------------------------------------------------------- logging

_SENSITIVE_KEY = re.compile(r'(token|authorization|password|secret|dsn|question|sql|credential)', re.I)
_LOGGER_LOCK = threading.Lock()


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = getattr(record, 'structured', None)
        if payload is None:
            payload = {'event': 'log', 'message': record.getMessage()}
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def get_logger():
    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, '_dramadata_configured', False):
        return logger
    with _LOGGER_LOCK:
        if not getattr(logger, '_dramadata_configured', False):
            logger.setLevel(logging.INFO)
            logger.propagate = True
            stream = logging.StreamHandler(sys.stderr)
            stream.setFormatter(_JsonFormatter())
            logger.addHandler(stream)
            path = os.getenv('API_LOG_PATH')
            if path:
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                handler = logging.FileHandler(path, encoding='utf-8')
                handler.setFormatter(_JsonFormatter())
                logger.addHandler(handler)
            logger._dramadata_configured = True
    return logger


def log_event(event, **fields):
    """Emit one JSON log line. Keys that look sensitive are dropped, not masked."""
    record = {'ts': round(time.time(), 3), 'event': event}
    rid = _request_id.get()
    if rid and 'request_id' not in fields:
        record['request_id'] = rid
    for key, value in fields.items():
        if _SENSITIVE_KEY.search(key):
            continue
        record[key] = value
    get_logger().info(event, extra={'structured': record})
    return record


def new_request_id():
    return uuid.uuid4().hex


def current_request_id():
    return _request_id.get()


def bind_request_id(value):
    return _request_id.set(value)


def reset_request_id(token):
    _request_id.reset(token)


# --------------------------------------------------------------------------- error codes

_DETAIL_CODES = {
    '日期或对比条件无效': 'PAIR_INPUT_INVALID',
    '问题超出支持范围或当前权限': 'PAIR_NOT_ALLOWED',
    '规划结果未通过校验，未执行查询': 'PAIR_PLAN_REJECTED',
    '发布批次或知识版本已变化': 'PAIR_VERSION_CHANGED',
    '无法取得完整数据及口径': 'PAIR_INCOMPLETE',
    '规划或查询服务暂不可用': 'PAIR_UNAVAILABLE',
    '需要有效的 API 凭证': 'AUTH_REQUIRED',
    '凭证无效': 'AUTH_INVALID',
    '认证配置不可用': 'AUTH_CONFIG_UNAVAILABLE',
    '无权访问该会话': 'SESSION_CONTEXT_FORBIDDEN',
    '该历史会话当前不可用': 'SESSION_CONTEXT_FORBIDDEN',
    '授权版本已变化，请重新请求': 'POLICY_CHANGED',
    '当前权限不允许访问该历史 Trace': 'TRACE_FORBIDDEN',
    '无权访问该 Trace': 'TRACE_FORBIDDEN',
    '当前权限不允许访问该 Trace': 'TRACE_FORBIDDEN',
    '无权访问该人工介入记录': 'HITL_FORBIDDEN',
    '会话不存在或旧会话不支持续问': 'SESSION_NOT_FOUND',
    '会话不存在': 'SESSION_NOT_FOUND',
    'Trace 不存在': 'TRACE_NOT_FOUND',
    '人工介入记录不存在': 'HITL_NOT_FOUND',
    '会话已过期，请新建会话': 'SESSION_EXPIRED',
    '同一会话已有请求正在处理': 'SESSION_BUSY',
    '同一幂等键已用于不同工单内容': 'IDEMPOTENCY_CONFLICT',
    '问题不能为空': 'QUESTION_EMPTY',
    '幂等键冲突': 'IDEMPOTENCY_KEY_MISMATCH',
    '并发名额已满': 'CAPACITY_EXHAUSTED',
    '应用状态库不可用': 'STATE_STORE_UNAVAILABLE',
    '暂无已发布数据，请先运行 pipeline': 'NO_PUBLISHED_DATA',
    '请求结果的持久化状态未知': 'PERSISTENCE_UNKNOWN',
    '应用状态库不可用或请求执行失败': 'STATE_STORE_OR_EXECUTION_FAILED',
    '历史 Trace 不可用': 'TRACE_ARCHIVE_UNAVAILABLE',
}
_STATUS_CODES = {400: 'BAD_REQUEST', 401: 'AUTH_REQUIRED', 403: 'FORBIDDEN', 404: 'NOT_FOUND',
                 405: 'METHOD_NOT_ALLOWED', 409: 'CONFLICT', 410: 'GONE', 422: 'VALIDATION_FAILED',
                 429: 'CAPACITY_EXHAUSTED', 500: 'INTERNAL_ERROR', 503: 'SERVICE_UNAVAILABLE'}


def error_code_for(status, detail):
    if isinstance(detail, str) and detail in _DETAIL_CODES:
        return _DETAIL_CODES[detail]
    if isinstance(detail, dict) and status == 503:
        return 'REQUEST_INCOMPLETE'
    if status == 404 and detail == 'Not Found':
        return 'ROUTE_NOT_FOUND'
    if status == 422 and isinstance(detail, str):
        return 'IDEMPOTENCY_KEY_INVALID'
    return _STATUS_CODES.get(status, 'HTTP_%d' % status)


# --------------------------------------------------------------------------- metrics

DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0)
_LABEL_VALUE = re.compile(r'^[A-Za-z0-9_./{}:-]{1,96}$')


def _label(value):
    value = str(value)
    return value if _LABEL_VALUE.match(value) else 'other'


class MetricsRegistry:
    def __init__(self, buckets=DEFAULT_BUCKETS):
        self._lock = threading.Lock()
        self._buckets = tuple(buckets)
        self._counters = {}  # (name, labels tuple) -> value
        self._hist = {}      # (name, labels tuple) -> [bucket counts..., +Inf count, sum]
        self._help = {}

    def inc(self, name, labels=(), amount=1.0, help_text=''):
        key = (name, tuple((k, _label(v)) for k, v in labels))
        with self._lock:
            self._help.setdefault(name, ('counter', help_text))
            self._counters[key] = self._counters.get(key, 0.0) + amount

    def observe(self, name, value, labels=(), help_text=''):
        if not math.isfinite(value) or value < 0:
            return
        key = (name, tuple((k, _label(v)) for k, v in labels))
        index = bisect.bisect_left(self._buckets, value)
        with self._lock:
            self._help.setdefault(name, ('histogram', help_text))
            row = self._hist.setdefault(key, [0] * (len(self._buckets) + 1) + [0.0])
            row[index] += 1
            row[-1] += value

    def reset(self):
        with self._lock:
            self._counters.clear()
            self._hist.clear()

    def render(self):
        with self._lock:
            counters = dict(self._counters)
            hist = {k: list(v) for k, v in self._hist.items()}
            helps = dict(self._help)
        lines = []
        for name in sorted(helps):
            kind, text = helps[name]
            lines.append('# HELP %s %s' % (name, text or name))
            lines.append('# TYPE %s %s' % (name, kind))
            if kind == 'counter':
                for (metric, labels), value in sorted(counters.items()):
                    if metric == name:
                        lines.append('%s%s %s' % (name, _fmt_labels(labels), _num(value)))
            else:
                for (metric, labels), row in sorted(hist.items()):
                    if metric != name:
                        continue
                    cumulative = 0
                    for bound, count in zip(self._buckets + (float('inf'),), row[:-1]):
                        cumulative += count
                        le = '+Inf' if bound == float('inf') else _num(bound)
                        lines.append('%s_bucket%s %d' % (name, _fmt_labels(labels + (('le', le),)), cumulative))
                    lines.append('%s_sum%s %s' % (name, _fmt_labels(labels), _num(row[-1])))
                    lines.append('%s_count%s %d' % (name, _fmt_labels(labels), cumulative))
        return '\n'.join(lines) + '\n'


def _fmt_labels(labels):
    if not labels:
        return ''
    return '{' + ','.join('%s="%s"' % (k, v) for k, v in labels) + '}'


def _num(value):
    return repr(float(value)) if not float(value).is_integer() else str(int(value)) if abs(value) < 1e15 else repr(float(value))


REGISTRY = MetricsRegistry()


def record_http(route, method, status, seconds):
    labels = (('route', route), ('method', method), ('status', str(status)))
    REGISTRY.inc('dramadata_http_requests_total', labels, help_text='HTTP requests by route template, method and status')
    REGISTRY.observe('dramadata_http_request_duration_seconds', seconds, labels,
                     help_text='HTTP request latency by route template, method and status')


def record_llm_call(outcome, seconds=None, usage=None):
    if current_request_id() and seconds is not None:
        counts = {}
        if isinstance(usage, dict):
            for direction, key in [('input', 'prompt_tokens'), ('output', 'completion_tokens')]:
                value = usage.get(key)
                if type(value) is int and 0 <= value < 2**53:
                    counts[direction + '_units'] = value
                    REGISTRY.inc('dramadata_llm_tokens_total', (('direction', direction),),
                                 amount=value, help_text='Provider reported token usage')
        log_event('ask.model', outcome=outcome, duration_ms=round(seconds * 1000, 3), **counts)
    REGISTRY.inc('dramadata_llm_calls_total', (('outcome', outcome),),
                 help_text='Model provider calls by outcome (ok/http_error/timeout/transport_error/invalid_response)')
    if seconds is not None:
        REGISTRY.observe('dramadata_llm_call_duration_seconds', seconds, (('outcome', outcome),),
                         help_text='Model provider call latency')


def record_question(backend, persistence, seconds):
    REGISTRY.observe(
        'dramadata_question_duration_seconds', seconds,
        (('backend', backend), ('persistence', persistence)),
        help_text='Question execution duration including terminal state writes',
    )


def record_state_write(backend, operation, outcome):
    REGISTRY.inc('dramadata_state_writes_total', (('backend', backend), ('operation', operation), ('outcome', outcome)),
                 help_text='Application state store write attempts by backend, operation and outcome')


def record_data_check(pipeline, status, *, metric=None, warning_count=0):
    REGISTRY.inc('dramadata_data_checks_total', (('pipeline', pipeline), ('status', status)),
                 help_text='Runtime data freshness and quality checks by pipeline and outcome')
    if current_request_id():
        log_event('ask.data_check', pipeline=pipeline, status=status, metric=metric, warning_count=warning_count)


_ALLOWED_KNOWLEDGE_BEHAVIORS = frozenset({'answer', 'refuse', 'clarify', 'error', 'unknown'})


def record_knowledge_outcome(behavior, reason_code, *, citation_count=0, degraded=False):
    cit_label = 'present' if citation_count > 0 else 'empty'
    beh_raw = str(behavior or 'unknown')
    beh_label = beh_raw if beh_raw in _ALLOWED_KNOWLEDGE_BEHAVIORS else 'other'
    reason_label = str(reason_code or 'NONE')
    REGISTRY.inc(
        'dramadata_knowledge_outcomes_total',
        (('behavior', beh_label), ('reason_code', reason_label), ('citations', cit_label)),
        help_text='Knowledge retrieval outcomes by behavior, reason code and citation presence',
    )
    if degraded:
        REGISTRY.inc(
            'dramadata_knowledge_degraded_total',
            (('reason_code', reason_label),),
            help_text='Degraded knowledge retrieval calls',
        )
    if current_request_id():
        log_event(
            'ask.knowledge',
            behavior=beh_label,
            reason_code=reason_label,
            citation_count=int(citation_count),
            degraded=bool(degraded),
        )


def parse_prometheus(text):
    """Parse the exposition produced by render() into {(name, labels frozenset): value}."""
    samples = {}
    for line in text.splitlines():
        if not line or line.startswith('#'):
            continue
        head, value = line.rsplit(' ', 1)
        if '{' in head:
            name, rest = head.split('{', 1)
            labels = frozenset(tuple(part.split('=', 1)) for part in re.findall(r'[a-z_]+="[^"]*"', rest))
            labels = frozenset((k, v.strip('"')) for k, v in labels)
        else:
            name, labels = head, frozenset()
        samples[(name, labels)] = float(value)
    return samples


def timed_stage(stage, *, classify_outcome=None):
    # Synchronous stages have inclusive timings. Only instrument bound requests.
    def decorate(fn):
        @functools.wraps(fn)
        def measured(*args, **kwargs):
            if not current_request_id():
                return fn(*args, **kwargs)
            start = time.perf_counter()
            outcome = 'ok'
            result = None
            try:
                result = fn(*args, **kwargs)
                if classify_outcome is not None:
                    try:
                        classified = classify_outcome(result)
                        if isinstance(classified, str) and classified:
                            outcome = classified
                    except Exception:
                        pass
                return result
            except Exception as exc:
                outcome = 'timeout' if isinstance(exc, TimeoutError) else 'error'
                raise
            finally:
                elapsed = time.perf_counter() - start
                try:
                    REGISTRY.observe('dramadata_stage_duration_seconds', elapsed,
                                     (('stage', stage), ('outcome', outcome)),
                                     help_text='Inclusive duration of request stages')
                    log_event('ask.stage', stage=stage, outcome=outcome,
                              duration_ms=round(elapsed * 1000, 3))
                except Exception:
                    pass  # Keep the original result or exception.
        return measured
    return decorate
