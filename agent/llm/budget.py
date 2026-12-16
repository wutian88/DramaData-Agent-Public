"""Persistent fail-closed live LLM switch and multi-process budget ledger.

No automatic retries. Unknown usage after transport (including timeout, HTTP
errors, or missing usage fields) immediately halts subsequent requests.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

import portalocker


def sanitize_endpoint(endpoint: str | None) -> str | None:
    if not isinstance(endpoint, str) or not endpoint:
        return endpoint
    parts = urlsplit(endpoint)
    if not parts.scheme and not parts.netloc:
        return endpoint
    netloc = parts.netloc.rsplit('@', 1)[-1]
    return urlunsplit((parts.scheme, netloc, parts.path, '', ''))


class LiveDisabledError(RuntimeError):
    """Raised when live LLM transport is disabled (LLM_ALLOW_LIVE != '1')."""


class BudgetStopped(RuntimeError):
    """Raised when a persistent budget ledger blocks further live requests."""


def is_live_allowed() -> bool:
    return os.getenv('LLM_ALLOW_LIVE') == '1'


def require_live_allowed() -> None:
    if not is_live_allowed():
        raise LiveDisabledError('Live LLM calls are disabled; set LLM_ALLOW_LIVE=1 to enable')


def initial_budget_state(max_requests: int, max_tokens: int) -> dict:
    return dict(max_requests=max_requests, max_tokens=max_tokens, known_tokens=0, calls=[])


class LiveBudgetGate:
    """Multi-process locked, atomic persistent ledger enforced at transport."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_requests: int = 20,
        max_tokens: int = 20000,
        output_reservation: int = 512,
        lock_timeout: float = 10.0,
        require_zero_reasoning: bool = True,
    ):
        if type(max_requests) is not int or not 1 <= max_requests <= 1000:
            raise ValueError('Invalid live budget max_requests (must be int in 1..1000)')
        if type(max_tokens) is not int or not 1 <= max_tokens <= 10_000_000:
            raise ValueError('Invalid live budget max_tokens (must be int in 1..10000000)')
        if type(output_reservation) is not int or not 1 <= output_reservation <= 4096:
            raise ValueError('Invalid live budget output_reservation (must be int in 1..4096)')
        if not isinstance(lock_timeout, (int, float)) or lock_timeout <= 0:
            raise ValueError('Invalid live budget lock_timeout')
        if type(require_zero_reasoning) is not bool:
            raise ValueError('Invalid require_zero_reasoning flag')
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_requests = max_requests
        self.max_tokens = max_tokens
        self.output_reservation = output_reservation
        self.lock_timeout = float(lock_timeout)
        self.require_zero_reasoning = require_zero_reasoning

    @classmethod
    def from_env(cls, *, default_output_reservation: int = 512) -> LiveBudgetGate | None:
        raw_path = os.getenv('LLM_BUDGET_LEDGER', '').strip()
        if not raw_path:
            return None
        try:
            max_requests = int(os.getenv('LLM_BUDGET_MAX_REQUESTS', '20'))
            max_tokens = int(os.getenv('LLM_BUDGET_MAX_TOKENS', '20000'))
            output_res = int(os.getenv('LLM_BUDGET_OUTPUT_RESERVATION', str(default_output_reservation)))
        except ValueError as exc:
            raise ValueError('Invalid LLM budget environment configuration') from exc
        return cls(
            raw_path,
            max_requests=max_requests,
            max_tokens=max_tokens,
            output_reservation=output_res,
        )

    @contextmanager
    def _lock(self):
        lock_path = self.path.with_name(self.path.name + '.lock')
        try:
            with portalocker.Lock(str(lock_path), timeout=self.lock_timeout):
                yield
        except portalocker.exceptions.LockException:
            raise BudgetStopped('Live budget ledger is locked; inspect pending call before resuming') from None

    def _read_state_unlocked(self) -> dict:
        if not self.path.exists():
            return initial_budget_state(self.max_requests, self.max_tokens)
        try:
            state = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise BudgetStopped('Live budget ledger is unreadable or corrupted') from exc
        if not isinstance(state, dict) or not isinstance(state.get('calls'), list):
            raise BudgetStopped('Live budget ledger schema is invalid')
        if (state.get('max_requests'), state.get('max_tokens')) != (self.max_requests, self.max_tokens):
            raise BudgetStopped('Existing live budget ledger limits may not be silently changed')
        computed_known = sum(c.get('tokens', 0) for c in state['calls'] if isinstance(c, dict) and c.get('status') == 'known')
        if state.get('known_tokens') != computed_known:
            raise BudgetStopped('Live budget ledger known_tokens integrity mismatch')
        return state

    def state(self) -> dict:
        with self._lock():
            return self._read_state_unlocked()

    def _write_atomic_unlocked(self, state: dict) -> None:
        temp = self.path.with_name(f'{self.path.name}.{uuid.uuid4().hex}.tmp')
        try:
            with temp.open('w', encoding='utf-8') as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        finally:
            if temp.exists():
                temp.unlink(missing_ok=True)

    def reservation(self, prompt: str) -> int:
        return len(prompt.encode('utf-8')) + 128 + self.output_reservation

    def _check_unlocked(self, prompt: str, state: dict) -> int:
        if state.get('halt_reason'):
            raise BudgetStopped(f"Live budget halted: {state['halt_reason']}")
        if any(not isinstance(c, dict) or c.get('status') != 'known' for c in state['calls']):
            raise BudgetStopped('Unknown or pending live LLM usage: further calls disabled')
        if len(state['calls']) >= self.max_requests:
            raise BudgetStopped('Live LLM request cap reached')
        reserved = self.reservation(prompt)
        if state['known_tokens'] + reserved > self.max_tokens:
            raise BudgetStopped('Insufficient remaining live LLM token budget for conservative reservation')
        return reserved

    def _accept_omission(self, model, endpoint, usage, result):
        return False

    def run(
        self,
        prompt: str,
        sender,
        *,
        model: str | None = None,
        endpoint: str | None = None,
        enable_thinking: bool | None = None,
    ) -> dict:
        require_live_allowed()
        with self._lock():
            state = self._read_state_unlocked()
            reserved = self._check_unlocked(prompt, state)
            call = dict(
                index=len(state['calls']) + 1,
                status='pending',
                started_at=time.time(),
                prompt_sha256=hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
                reserved_tokens=reserved,
                output_reservation=self.output_reservation,
                model=model,
                endpoint=sanitize_endpoint(endpoint),
            )
            state['calls'].append(call)
            self._write_atomic_unlocked(state)
            try:
                result = sender(prompt)
            except BaseException as exc:
                call.update(
                    status='unknown',
                    error_type=type(exc).__name__,
                    status_code=getattr(exc, 'status_code', None),
                    request_id=getattr(exc, 'request_id', None),
                    evidence_id=getattr(exc, 'evidence_id', None),
                    finished_at=time.time(),
                )
                self._write_atomic_unlocked(state)
                raise
            usage = result.get('usage') or {}
            tokens = usage.get('total_tokens')
            if tokens is None and all(type(usage.get(k)) is int and usage[k] >= 0 for k in ('prompt_tokens', 'completion_tokens')):
                tokens = usage['prompt_tokens'] + usage['completion_tokens']
            if type(tokens) is not int or tokens < 0:
                call.update(status='unknown', error_type='MissingUsage')
            else:
                call.update(status='known', tokens=tokens, usage=usage)
                state['known_tokens'] += tokens
            call.update(
                finish_reason=result.get('finish_reason'),
                request_id=result.get('request_id'),
                evidence_id=result.get('evidence_id'),
                completion_id=result.get('completion_id'),
                finished_at=time.time(),
            )
            if enable_thinking is False:
                details = usage.get('completion_tokens_details') or {}
                observed = details.get('reasoning_tokens') if isinstance(details, dict) else '<invalid>'
                call['observed_reasoning_tokens'] = observed
                if self._accept_omission(model, endpoint, usage, result):
                    call['reasoning_policy'] = 'beijing_deepseek_missing_key'
                elif self.require_zero_reasoning:
                    if type(observed) is not int or observed != 0:
                        state['halt_reason'] = 'thinking_disabled_not_verified'
                else:
                    if observed is not None and (type(observed) is not int or observed != 0):
                        state['halt_reason'] = 'thinking_disabled_not_verified'
            self._write_atomic_unlocked(state)
            return result
