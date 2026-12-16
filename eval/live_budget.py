"""Persistent, fail-closed model request ledger. No automatic retries.

Known-token limits are observed usage limits, not a vendor billing guarantee.
Conservative preflight reservation and stopping on any unknown usage reduce risk.
The request count is hard capped, including timeouts and crashed pending calls.
"""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import os
import time


from agent.llm.budget import BudgetStopped


class BudgetGate:
    def __init__(self, model, path, *, max_requests, max_tokens,output_reservation=4096,before_first_call=None):
        if type(max_requests) is not int or type(max_tokens) is not int or not 1<=max_requests<=20 or not 1<=max_tokens<=20000:
            raise ValueError('M2.0 authorization cap: 20 requests, 20000 known tokens')
        self.model=model;self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.max_requests=max_requests;self.max_tokens=max_tokens
        if type(output_reservation) is not int or not 1<=output_reservation<=4096:raise ValueError('Invalid output reservation')
        self.output_reservation=output_reservation;self.before_first_call=before_first_call;self._started=False

    def state(self):
        if not self.path.exists():
            return dict(max_requests=self.max_requests,max_tokens=self.max_tokens,known_tokens=0,calls=[])
        state=json.loads(self.path.read_text(encoding='utf-8'))
        if (state['max_requests'],state['max_tokens'])!=(self.max_requests,self.max_tokens):
            raise BudgetStopped('Existing ledger limits may not be silently changed')
        return state

    def _write(self,state):
        temp=self.path.with_suffix('.tmp')
        with temp.open('w',encoding='utf-8') as stream:
            json.dump(state,stream,ensure_ascii=False,indent=2)
            stream.flush();os.fsync(stream.fileno())
        temp.replace(self.path)

    @contextmanager
    def _lock(self):
        lock=self.path.with_suffix('.lock')
        try:fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
        except FileExistsError:raise BudgetStopped('Ledger is locked; inspect pending request before resuming') from None
        try:yield
        finally:os.close(fd);lock.unlink()

    def generate(self,prompt):
        with self._lock():
            state=self.state()
            reservation=self.check_prompt(prompt,state)
            if not self._started and self.before_first_call is not None:self.before_first_call()
            self._started=True
            call=dict(index=len(state['calls'])+1,status='pending',started_at=time.time(),
                      prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),reserved_tokens=reservation,**self.call_context())
            state['calls'].append(call);self._write(state)
            try:
                enter=getattr(self.model,'_enter_external_gate',None)
                if callable(enter):
                    with enter(self):
                        result=self.model.generate(prompt)
                else:
                    result=self.model.generate(prompt)
            except BaseException as exc:
                call.update(status='unknown',error_type=type(exc).__name__,request_id=getattr(exc,'request_id',None),
                            evidence_id=getattr(exc,'evidence_id',None),status_code=getattr(exc,'status_code',None));self._write(state)
                raise
            usage=result.get('usage') or {}
            tokens=usage.get('total_tokens')
            if tokens is None and all(type(usage.get(k)) is int and usage[k]>=0 for k in ('prompt_tokens','completion_tokens')):
                tokens=usage['prompt_tokens']+usage['completion_tokens']
            if type(tokens) is not int or tokens<0:
                call.update(status='unknown',error_type='MissingUsage')
            else:
                call.update(status='known',tokens=tokens,usage=usage)
                state['known_tokens']+=tokens
            call.update(finish_reason=result.get('finish_reason'),request_id=result.get('request_id'),
                        evidence_id=result.get('evidence_id'),
                        completion_id=result.get('completion_id'),finished_at=time.time())
            if getattr(self.model,'enable_thinking',None) is False:
                observed=(usage.get('completion_tokens_details') or {}).get('reasoning_tokens')
                call['observed_reasoning_tokens']=observed
                if observed!=0:state['halt_reason']='thinking_disabled_not_verified'
            self._write(state)
            return result

    def call_context(self):
        return {}

    def reservation(self,prompt):
        if getattr(self.model, 'max_tokens', 0) > self.output_reservation:
            raise BudgetStopped('LLM_MAX_TOKENS exceeds output reservation')
        # UTF-8 byte bound plus requested output reserve. This is not a vendor
        # billing guarantee; thinking-off is checked from observed usage.
        return len(prompt.encode('utf-8'))+128+self.output_reservation

    def arm_first_call(self,callback):
        # Starts a new batch callback, never a new spending ledger.
        self.before_first_call=callback;self._started=False

    def check_prompt(self,prompt,state=None):
        state=self.state() if state is None else state
        if state.get('halt_reason'):raise BudgetStopped(state['halt_reason'])
        if any(c['status']!='known' for c in state['calls']):raise BudgetStopped('Unknown or pending provider usage: further calls disabled')
        if len(state['calls'])>=self.max_requests:raise BudgetStopped('Request cap reached')
        reservation=self.reservation(prompt)
        if state['known_tokens']+reservation>self.max_tokens:raise BudgetStopped('Insufficient remaining known-token budget for conservative reservation')
        return reservation

    def preview(self,prompts):
        state=self.state();remaining_calls=self.max_requests-len(state['calls'])
        remaining_tokens=self.max_tokens-state['known_tokens'];reservations=[self.reservation(p) for p in prompts]
        safe_prefix=0;available=remaining_tokens
        for tokens in reservations[:max(0,remaining_calls)]:
            if tokens>available:break
            available-=tokens;safe_prefix+=1
        blocked=bool(state.get('halt_reason')) or any(c['status']!='known' for c in state['calls'])
        return dict(planned_requests=len(prompts),remaining_request_cap=remaining_calls,remaining_known_token_budget=remaining_tokens,
                    reservation_tokens=reservations,worst_case_reserved_prefix=0 if blocked else safe_prefix,
                    whole_batch_fits=not blocked and len(prompts)<=remaining_calls and sum(reservations)<=remaining_tokens,
                    first_call_fits=not blocked and bool(reservations) and remaining_calls>0 and reservations[0]<=remaining_tokens,
                    actual_usable_calls_unknown_until_usage=True,blocked_by_unknown_usage=blocked)
