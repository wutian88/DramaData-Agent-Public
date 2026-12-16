"""Sliding-window Prometheus alert evaluator for local staging and ops.

Reads Prometheus text exposition 0.0.4 (from ``agent.observability.REGISTRY`` or
``/ops/metrics``), tracks timestamped snapshots over a sliding window, evaluates
threshold rules with minimum sample guards, suppresses duplicate notifications while
firing, and emits a single recovery notification when transitioning back to resolved.
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import signal
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener

from agent.observability import REGISTRY
from governance.alerts import alert

LOGGER = logging.getLogger('dramadata.alerts')
_SAMPLE_RE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|NaN|[+-]?Inf)$')
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="([^"]*)"')
_OPENER = build_opener(ProxyHandler({}))


@dataclass(frozen=True)
class AlertRule:
    name: str
    metric_kind: str  # 'ask_503_ratio' | 'ask_429_ratio' | 'ask_p95_seconds' | 'state_write_failures' | 'llm_timeouts'
    threshold: float
    window_s: int = 300
    min_samples: int = 10
    for_s: int = 0
    cooldown_s: int = 300
    severity: str = 'warning'


DEFAULT_RULES = (
    AlertRule(name='ask_503_ratio_high', metric_kind='ask_503_ratio', threshold=0.05, window_s=300, min_samples=10, for_s=0, cooldown_s=300, severity='critical'),
    AlertRule(name='ask_429_ratio_high', metric_kind='ask_429_ratio', threshold=0.10, window_s=300, min_samples=10, for_s=0, cooldown_s=300, severity='warning'),
    AlertRule(name='ask_p95_latency_high', metric_kind='ask_p95_seconds', threshold=2.0, window_s=300, min_samples=10, for_s=0, cooldown_s=300, severity='warning'),
    AlertRule(name='state_write_failures_high', metric_kind='state_write_failures', threshold=1.0, window_s=300, min_samples=1, for_s=0, cooldown_s=300, severity='critical'),
    AlertRule(name='llm_timeouts_high', metric_kind='llm_timeouts', threshold=1.0, window_s=300, min_samples=1, for_s=0, cooldown_s=300, severity='warning'),
)


def parse_exposition(text: str):
    """Parse Prometheus 0.0.4 text into counters and histogram buckets."""
    samples = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        match = _SAMPLE_RE.match(line)
        if not match:
            continue
        name, label_str, val_str = match.groups()
        labels = dict(_LABEL_RE.findall(label_str)) if label_str else {}
        samples.append((name, labels, float(val_str)))
    return samples


def _extract_snapshot(text: str, ts: float):
    ask_total = 0.0
    ask_429 = 0.0
    ask_503 = 0.0
    ask_buckets = {}  # le_float -> cumulative_count
    llm_timeouts = 0.0
    state_write_failures = 0.0
    for name, labels, value in parse_exposition(text):
        if name == 'dramadata_http_requests_total' and labels.get('route') == '/ask':
            ask_total += value
            if labels.get('status') == '429':
                ask_429 += value
            elif labels.get('status') == '503':
                ask_503 += value
        elif name == 'dramadata_http_request_duration_seconds_bucket' and labels.get('route') == '/ask':
            le_raw = labels.get('le', '')
            bound = float('inf') if le_raw == '+Inf' else float(le_raw)
            ask_buckets[bound] = ask_buckets.get(bound, 0.0) + value
        elif name == 'dramadata_llm_calls_total' and labels.get('outcome') == 'timeout':
            llm_timeouts += value
        elif name == 'dramadata_state_writes_total' and labels.get('outcome') == 'error':
            state_write_failures += value
    return {
        'ts': float(ts),
        'ask_total': ask_total,
        'ask_429': ask_429,
        'ask_503': ask_503,
        'ask_buckets': ask_buckets,
        'llm_timeouts': llm_timeouts,
        'state_write_failures': state_write_failures,
    }


def _histogram_quantile(delta_buckets: dict[float, float], quantile: float) -> float | None:
    if not delta_buckets:
        return None
    items = sorted(delta_buckets.items(), key=lambda kv: kv[0])
    total = items[-1][1]
    if total <= 0:
        return None
    target = quantile * total
    prev_bound = 0.0
    prev_cum = 0.0
    for bound, cum in items:
        if cum >= target:
            if bound == float('inf'):
                return prev_bound
            bucket_count = cum - prev_cum
            if bucket_count <= 0:
                return bound
            fraction = (target - prev_cum) / bucket_count
            return round(prev_bound + fraction * (bound - prev_bound), 6)
        prev_bound = bound
        prev_cum = cum
    return prev_bound


def fetch_ops_metrics(url: str = 'http://127.0.0.1:8019/ops/metrics', timeout: float = 3.0) -> str:
    req = Request(url, headers={'Accept': 'text/plain; version=0.0.4'})
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.read().decode('utf-8')


class AlertEvaluator:
    """Evaluates AlertRule definitions over a sliding window of metric snapshots."""

    def __init__(self, rules=DEFAULT_RULES, *, root='data/warehouse/alerts', webhook=None, now_fn=time.time):
        self.rules = tuple(rules)
        self.root = Path(root)
        self.webhook = webhook
        self.now_fn = now_fn
        self._snapshots = deque()
        self._state = {}  # rule.name -> dict(status, pending_since, last_notified_at, last_value)
        self._max_window = max((r.window_s for r in self.rules), default=300)

    def _window_deltas(self, now: float, window_s: int):
        cutoff = now - window_s
        latest = self._snapshots[-1]
        baseline = None
        for snap in self._snapshots:
            if snap['ts'] >= cutoff:
                baseline = snap
                break
        if baseline is None or baseline is latest:
            # Single snapshot or brand new window: use zeros as baseline if no prior snapshot exists
            base_total = base_429 = base_503 = base_llm = base_sw = 0.0
            base_buckets = {}
        else:
            # Find the snapshot immediately before cutoff if available so events between cutoff and first snap count,
            # otherwise subtract the oldest in-window baseline.
            idx = list(self._snapshots).index(baseline)
            ref = self._snapshots[idx - 1] if idx > 0 else None
            if ref is None:
                base_total = base_429 = base_503 = base_llm = base_sw = 0.0
                base_buckets = {}
            else:
                base_total = ref['ask_total']
                base_429 = ref['ask_429']
                base_503 = ref['ask_503']
                base_llm = ref['llm_timeouts']
                base_sw = ref['state_write_failures']
                base_buckets = ref['ask_buckets']

        def diff(cur, prev):
            return cur - prev if cur >= prev else cur

        delta_buckets = {}
        for bound, cur_val in latest['ask_buckets'].items():
            prev_val = base_buckets.get(bound, 0.0)
            delta_buckets[bound] = cur_val - prev_val if cur_val >= prev_val else cur_val

        return {
            'ask_total': diff(latest['ask_total'], base_total),
            'ask_429': diff(latest['ask_429'], base_429),
            'ask_503': diff(latest['ask_503'], base_503),
            'ask_buckets': delta_buckets,
            'llm_timeouts': diff(latest['llm_timeouts'], base_llm),
            'state_write_failures': diff(latest['state_write_failures'], base_sw),
        }

    def _compute_metric(self, rule: AlertRule, deltas: dict):
        kind = rule.metric_kind
        ask_total = deltas['ask_total']
        if kind == 'ask_503_ratio':
            if ask_total < rule.min_samples or ask_total <= 0:
                return None, int(ask_total), deltas['ask_503'], ask_total
            return deltas['ask_503'] / ask_total, int(ask_total), deltas['ask_503'], ask_total
        if kind == 'ask_429_ratio':
            if ask_total < rule.min_samples or ask_total <= 0:
                return None, int(ask_total), deltas['ask_429'], ask_total
            return deltas['ask_429'] / ask_total, int(ask_total), deltas['ask_429'], ask_total
        if kind == 'ask_p95_seconds':
            if ask_total < rule.min_samples or ask_total <= 0:
                return None, int(ask_total), None, ask_total
            q = _histogram_quantile(deltas['ask_buckets'], 0.95)
            return q, int(ask_total), q, ask_total
        if kind == 'state_write_failures':
            val = deltas['state_write_failures']
            if val < 0:
                return None, 0, None, None
            return val, int(val), val, 1.0
        if kind == 'llm_timeouts':
            val = deltas['llm_timeouts']
            if val < 0:
                return None, 0, None, None
            return val, int(val), val, 1.0
        raise ValueError(f'Unknown metric_kind: {kind}')

    def _notify(self, rule: AlertRule, state: str, value: float, samples: int, now: float):
        message = (
            f'[{state.upper()}][{rule.severity}] {rule.name}: '
            f'value={round(value, 6)} threshold={rule.threshold} '
            f'window_s={rule.window_s} samples={samples}'
        )
        delivery_error = None
        try:
            alert(message, self.root, webhook=self.webhook)
        except Exception as exc:
            delivery_error = type(exc).__name__
            LOGGER.warning('alert webhook delivery failed rule=%s error=%s', rule.name, delivery_error)
        event = {
            'ts': round(now, 3),
            'rule': rule.name,
            'state': state,
            'severity': rule.severity,
            'value': round(value, 6),
            'threshold': rule.threshold,
            'window_s': rule.window_s,
            'samples': samples,
            'message': message,
            'delivery_error': delivery_error,
        }
        self._append_event(event)
        return event

    def _append_event(self, event: dict):
        path = self.root / 'alert_events.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(event, ensure_ascii=False) + '\n')

    def evaluate_text(self, text: str | None = None):
        now = float(self.now_fn())
        raw_text = REGISTRY.render() if text is None else text
        snap = _extract_snapshot(raw_text, now)
        self._snapshots.append(snap)
        keep_after = now - (self._max_window * 2)
        while len(self._snapshots) > 2 and self._snapshots[0]['ts'] < keep_after:
            self._snapshots.popleft()

        notifications = []
        statuses = {}
        for rule in self.rules:
            deltas = self._window_deltas(now, rule.window_s)
            value, samples, numerator, denominator = self._compute_metric(rule, deltas)
            st = self._state.setdefault(rule.name, {
                'status': 'inactive',
                'pending_since': None,
                'last_notified_at': None,
                'last_value': None,
            })

            if value is None:
                statuses[rule.name] = {
                    'status': st['status'], 'value': None, 'samples': samples,
                    'numerator': numerator, 'denominator': denominator,
                }
                continue

            st['last_value'] = value
            breached = value >= rule.threshold
            if breached:
                if st['status'] in ('inactive', 'resolved'):
                    if rule.for_s <= 0:
                        st['status'] = 'firing'
                        st['pending_since'] = None
                        st['last_notified_at'] = now
                        notifications.append(self._notify(rule, 'firing', value, samples, now))
                    else:
                        st['status'] = 'pending'
                        st['pending_since'] = now
                elif st['status'] == 'pending':
                    if now - (st['pending_since'] or now) >= rule.for_s:
                        st['status'] = 'firing'
                        st['pending_since'] = None
                        st['last_notified_at'] = now
                        notifications.append(self._notify(rule, 'firing', value, samples, now))
                elif st['status'] == 'firing':
                    last = st['last_notified_at'] or 0.0
                    if rule.cooldown_s > 0 and (now - last) >= rule.cooldown_s:
                        st['last_notified_at'] = now
                        notifications.append(self._notify(rule, 'firing', value, samples, now))
            else:
                if st['status'] == 'firing':
                    st['status'] = 'resolved'
                    st['pending_since'] = None
                    st['last_notified_at'] = now
                    notifications.append(self._notify(rule, 'resolved', value, samples, now))
                elif st['status'] in ('pending', 'resolved'):
                    st['status'] = 'inactive'
                    st['pending_since'] = None

            statuses[rule.name] = {
                'status': st['status'], 'value': round(value, 6), 'samples': samples,
                'numerator': numerator, 'denominator': denominator,
            }

        return {'ts': round(now, 3), 'statuses': statuses, 'notifications': notifications}


def run_poller(
    *,
    url: str = 'http://127.0.0.1:8019/ops/metrics',
    interval_s: float = 15.0,
    timeout_s: float = 3.0,
    rules=DEFAULT_RULES,
    root: str | Path = 'data/warehouse/alerts',
    webhook: str | None = None,
    max_ticks: int | None = None,
    stop_event: threading.Event | None = None,
    fetch_fn=fetch_ops_metrics,
    now_fn=time.time,
    on_tick=None,
):
    """Periodically scrape Prometheus /ops/metrics over HTTP and evaluate alert rules."""
    stop = stop_event or threading.Event()
    evaluator = AlertEvaluator(rules=rules, root=root, webhook=webhook, now_fn=now_fn)
    ticks = 0
    errors = 0
    history = []
    while not stop.is_set():
        ticks += 1
        try:
            text = fetch_fn(url, timeout=timeout_s)
            res = evaluator.evaluate_text(text)
            history.append(res)
            if on_tick is not None:
                on_tick(ticks, res)
        except Exception as exc:
            errors += 1
            LOGGER.warning('alert poller scrape failed url=%s error=%s', url, type(exc).__name__)
        if max_ticks is not None and ticks >= max_ticks:
            break
        if stop.wait(max(0.0, float(interval_s))):
            break
    return {'ticks': ticks, 'errors': errors, 'history': history}


def _build_rules_from_args(args):
    if not args.rule:
        return DEFAULT_RULES
    matched = [r for r in DEFAULT_RULES if r.name == args.rule]
    if not matched:
        raise ValueError(f'Unknown rule: {args.rule}')
    base = matched[0]
    return (
        AlertRule(
            name=base.name,
            metric_kind=base.metric_kind,
            threshold=base.threshold if args.threshold is None else args.threshold,
            window_s=base.window_s if args.window is None else args.window,
            min_samples=base.min_samples if args.min_samples is None else args.min_samples,
            for_s=base.for_s,
            cooldown_s=base.cooldown_s if args.cooldown is None else args.cooldown,
            severity=base.severity,
        ),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description='DramaData periodic alert evaluator for /ops/metrics')
    parser.add_argument('--url', default='http://127.0.0.1:8019/ops/metrics')
    parser.add_argument('--interval', type=float, default=15.0)
    parser.add_argument('--timeout', type=float, default=3.0)
    parser.add_argument('--rule', default=None, help='Evaluate only the named rule from DEFAULT_RULES')
    parser.add_argument('--window', type=int, default=None)
    parser.add_argument('--threshold', type=float, default=None)
    parser.add_argument('--min-samples', type=int, default=None)
    parser.add_argument('--cooldown', type=int, default=None)
    parser.add_argument('--webhook', default=None)
    parser.add_argument('--root', default='data/warehouse/alerts')
    parser.add_argument('--max-ticks', type=int, default=None)
    parser.add_argument('--summary-out', default=None, help='Optional JSON path to write poller tick history on exit')
    args = parser.parse_args(argv)

    stop = threading.Event()

    def _stop(_signum, _frame):
        stop.set()

    sigs = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, 'SIGBREAK'):
        sigs.append(signal.SIGBREAK)
    for sig in sigs:
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass

    rules = _build_rules_from_args(args)
    result = run_poller(
        url=args.url,
        interval_s=args.interval,
        timeout_s=args.timeout,
        rules=rules,
        root=args.root,
        webhook=args.webhook,
        max_ticks=args.max_ticks,
        stop_event=stop,
    )
    if args.summary_out:
        out_path = Path(args.summary_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
