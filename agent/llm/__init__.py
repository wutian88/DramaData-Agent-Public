"""Explicit mock and compatible HTTP LLM providers; never silently falls back."""
from contextlib import contextmanager
import os,json,time,math,hashlib,uuid,threading,http.client
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
import urllib.request
import urllib.error

from agent.llm.diagnostics import failure_category
from agent.llm.budget import (
    BudgetStopped,
    LiveBudgetGate,
    LiveDisabledError,
    is_live_allowed,
    require_live_allowed,
)


def _parse_retry_after(headers):
    raw = headers.get('retry-after') or headers.get('Retry-After') if headers else None
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return min(val, 60.0)


class LLMHTTPError(RuntimeError):
    def __init__(self,status_code,request_id=None,evidence_id=None,provider_code=None,retry_after=None):
        self.status_code=status_code;self.request_id=request_id;self.evidence_id=evidence_id
        self.provider_code=provider_code
        self.retry_after=retry_after
        super().__init__('Model HTTP request failed: '+str(status_code))

class LLMTransportError(RuntimeError):
    pass

class Step5HTTPErrorProcessor(urllib.request.HTTPErrorProcessor):
    def http_response(self, request, response):
        if 300 <= response.code < 400:
            raise urllib.error.HTTPError(
                request.full_url, response.code, "Step 5 redirect denied", response.info(), response,
            )
        return super().http_response(request, response)

    https_response = http_response


def _step5_provider_code(payload):
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    top_code = payload.get("code")
    if error is None and top_code is None:
        return None
    if error is None and top_code == "" and isinstance(payload.get("choices"), list) and payload["choices"]:
        return None
    code = error.get("code") if isinstance(error, dict) else None
    if code is None:
        code = top_code
    return code if isinstance(code, str) and 0 < len(code) <= 128 else "<unmapped>"


def _sanitize_step5_scalar(value):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:256]
    return f"<{type(value).__name__}>"


def _sanitize_step5_error_value(value):
    if isinstance(value, dict):
        return {k: _sanitize_step5_scalar(value[k]) for k in ("type", "code", "param", "status", "message") if k in value}
    return _sanitize_step5_scalar(value)


def _sanitize_step5_response_metadata(http_status, headers, payload=None, provider_code=None):
    header_names = sorted({str(k).lower() for k in (headers.keys() if hasattr(headers, "keys") else ())})
    x_request_id = headers.get("x-request-id") or headers.get("X-Request-Id") if hasattr(headers, "get") else None
    if not x_request_id and isinstance(payload, dict):
        x_request_id = payload.get("request_id")
    if x_request_id is not None and not isinstance(x_request_id, str):
        x_request_id = _sanitize_step5_scalar(x_request_id)
    meta = {
        "http_status": http_status,
        "response_header_names": header_names,
        "x_request_id": x_request_id[:128] if isinstance(x_request_id, str) else x_request_id,
        "provider_code": provider_code,
    }
    if isinstance(payload, dict):
        meta["top_level_keys"] = sorted(payload.keys())
        meta_fields = {}
        for key in ("error", "code", "object", "system_fingerprint", "model"):
            if key in payload:
                meta_fields[key] = (
                    _sanitize_step5_error_value(payload[key])
                    if key == "error"
                    else _sanitize_step5_scalar(payload[key])
                )
        meta["metadata_fields"] = meta_fields
        choices = payload.get("choices")
        first_choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        meta["finish_reason"] = (
            _sanitize_step5_scalar(first_choice.get("finish_reason")) if first_choice is not None else None
        )
        raw_usage = payload.get("usage")
        meta["usage"] = dict(raw_usage) if isinstance(raw_usage, dict) else None
        reasoning_paths = []
        containers = [("", payload)]
        if first_choice is not None:
            containers.append(("choices[0].", first_choice))
            first_msg = first_choice.get("message")
            if isinstance(first_msg, dict):
                containers.append(("choices[0].message.", first_msg))
        for prefix, mapping in containers:
            for k in mapping.keys():
                lower_k = str(k).lower()
                if "reasoning" in lower_k or "thinking" in lower_k:
                    reasoning_paths.append(f"{prefix}{k}")
        meta["reasoning_key_paths"] = sorted(reasoning_paths)
    return meta


def _step5_http_error_payload(exc):
    try:
        raw = exc.read(65537)
    except (OSError, http.client.HTTPException):
        return "<unmapped>", None
    if not raw or not raw.strip():
        return None, None
    if len(raw) > 65536:
        return "<unmapped>", None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return "<unmapped>", None
    if not isinstance(parsed, dict):
        return "<unmapped>", None
    return _step5_provider_code(parsed), parsed


def _step5_http_error_code(exc):
    return _step5_http_error_payload(exc)[0]


class MockLLM:
    name='mock'
    def generate(self,prompt):
        raise ValueError('Mock supports deterministic metric templates only; no fabricated SQL')

class CompatibleLLM:
    name='live'
    def __init__(self,*,budget_gate=None,step5_metadata=False,max_tokens=None,transient_max_retries=None):
        self.key=os.getenv('LLM_API_KEY')
        self.model=os.getenv('LLM_MODEL')
        self.base=os.getenv('LLM_BASE_URL','https://api.openai.com/v1').rstrip('/')
        if not self.key: raise ValueError('Live mode requires LLM_API_KEY')
        if not self.model: raise ValueError('Live mode requires LLM_MODEL')
        self.timeout=float(os.getenv('LLM_TIMEOUT_SECONDS','30'))
        self.max_tokens=int(os.getenv('LLM_MAX_TOKENS','512')) if max_tokens is None else max_tokens
        retries = int(os.getenv('LLM_TRANSIENT_MAX_RETRIES','0')) if transient_max_retries is None else int(transient_max_retries)
        if not 0 <= retries <= 2:
            raise ValueError('LLM_TRANSIENT_MAX_RETRIES must be in [0, 2]')
        self._transient_max_retries=retries
        thinking=os.getenv('LLM_ENABLE_THINKING')
        if thinking not in (None,'true','false'):
            raise ValueError('LLM_ENABLE_THINKING must be true or false')
        self.enable_thinking=None if thinking is None else thinking=='true'
        if not math.isfinite(self.timeout) or not 0<self.timeout<=120 or type(self.max_tokens) is not int or not 1<=self.max_tokens<=4096:raise ValueError('Invalid LLM timeout/output budget')
        if budget_gate is not None and not isinstance(budget_gate,LiveBudgetGate):
            raise TypeError('budget_gate must be a LiveBudgetGate instance')
        self._budget_gate=budget_gate
        self._step5_metadata=step5_metadata
        self._open = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}), Step5HTTPErrorProcessor()).open
            if step5_metadata else None
        )
        self.step5_transport_attempts = 0
        self.step5_last_outbound_messages = None
        self.step5_last_response_metadata = None
        self._external_gate_state=threading.local()

    @contextmanager
    def _enter_external_gate(self,gate):
        from eval.live_budget import BudgetGate
        if not isinstance(gate,BudgetGate):
            raise TypeError('External gate must be a BudgetGate instance')
        previous=getattr(self._external_gate_state,'gate',None)
        self._external_gate_state.gate=gate
        try:
            yield
        finally:
            self._external_gate_state.gate=previous

    def generate(self,prompt):
        # Enforce default-deny live switch and persistent budget ledger at the actual send point.
        require_live_allowed()
        external_gate=getattr(self._external_gate_state,'gate',None)
        if external_gate is not None:
            return self._send_once(prompt)
        gate=self._budget_gate or LiveBudgetGate.from_env(default_output_reservation=self.max_tokens)
        if gate is None:
            raise BudgetStopped('Live LLM requires a configured persistent budget ledger (LLM_BUDGET_LEDGER or explicit budget_gate)')
        if self.max_tokens > gate.output_reservation:
            raise BudgetStopped('LLM_MAX_TOKENS exceeds output reservation')
        return gate.run(prompt,self._send_with_retry,model=self.model,endpoint=self.base,enable_thinking=self.enable_thinking)

    def _send_with_retry(self,prompt):
        retries = 0 if self._step5_metadata else self._transient_max_retries
        for attempt in range(retries + 1):
            try:
                return self._send_once(prompt)
            except LLMHTTPError as exc:
                if exc.status_code != 429 or attempt >= retries:
                    raise
                delay = exc.retry_after if exc.retry_after is not None else 0.05 * (2 ** attempt)
                time.sleep(min(delay, 2.0))
            except Exception as exc:
                if getattr(exc, 'category', None) not in ('open_timeout', 'connection_refused', 'connection_reset') or attempt >= retries:
                    raise
                time.sleep(min(0.05 * (2 ** attempt), 2.0))

    def _send_once(self,prompt):
        payload={'model':self.model,'messages':[{'role':'user','content':prompt}],'temperature':0,'max_tokens':self.max_tokens}
        if self.enable_thinking is not None:payload['enable_thinking']=self.enable_thinking
        body=json.dumps(payload).encode()
        request=urllib.request.Request(self.base+'/chat/completions',data=body,headers={'Authorization':'Bearer '+self.key,'Content-Type':'application/json'})
        # Capture safe parameters from the exact serialized transport body.
        # No headers, prompt text, response body or reasoning content are stored.
        evidence_dir=Path(os.getenv('LLM_EVIDENCE_DIR',str(Path(__file__).resolve().parents[2]/'data/llm_evidence')))
        evidence_dir.mkdir(parents=True,exist_ok=True)
        evidence_id=uuid.uuid4().hex
        parts=urlsplit(request.full_url)
        endpoint=urlunsplit((parts.scheme,parts.netloc.rsplit('@',1)[-1],parts.path,'',''))
        sent=json.loads(request.data)
        evidence=dict(id=evidence_id,captured_at=time.time(),endpoint=endpoint,
                      body_parameters={k:sent[k] for k in ('model','temperature','max_tokens','enable_thinking') if k in sent},
                      top_level_keys=sorted(sent),
                      message_roles=[m['role'] for m in sent['messages']],
                      prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
                      transport_body_sha256=hashlib.sha256(request.data).hexdigest(),
                      boundary='Actual serialized request parameters before transport; not proof of server receipt or billing')
        with (evidence_dir/(evidence_id+'.request.json')).open('x',encoding='utf-8') as stream:
            json.dump(evidence,stream,ensure_ascii=False,indent=2)
        def record_outcome(**fields):
            try:
                from agent.observability import record_llm_call
                status_=fields.get('status')
                error_type=fields.get('error_type') or ''
                outcome=('ok' if status_=='response_received' else 'http_error' if status_=='http_error'
                         else 'invalid_response' if status_=='invalid_response'
                         else 'timeout' if ('timeout' in error_type.lower() or fields.get('category','').endswith('_timeout')) else 'transport_error')
                record_llm_call(outcome, time.perf_counter()-start, fields.get('usage'))
            except Exception:
                pass
            with (evidence_dir/(evidence_id+'.outcome.json')).open('x',encoding='utf-8') as stream:
                json.dump(dict(id=evidence_id,recorded_at=time.time(),**fields),stream,ensure_ascii=False,indent=2)
        phase='open'
        start=time.perf_counter()
        request_id=None
        try:
            if self._step5_metadata:
                self.step5_last_outbound_messages = sent.get('messages')
                self.step5_last_response_metadata = None
                self.step5_transport_attempts += 1
            open_request = self._open if self._step5_metadata else urllib.request.urlopen
            with open_request(request,timeout=self.timeout) as response:
                headers=getattr(response,'headers',{})
                request_id=headers.get('x-request-id') or headers.get('X-Request-Id')
                phase='read'
                raw=response.read(1000001)
                phase='decode'
                if len(raw)>1000000:raise ValueError('LLM response exceeds byte budget')
                payload=json.loads(raw)
                if not isinstance(payload,dict):raise ValueError('Response must be an object')
                request_id=request_id or payload.get('request_id')
                if self._step5_metadata:
                    self.step5_last_response_metadata = _sanitize_step5_response_metadata(
                        getattr(response, 'status', getattr(response, 'code', 200)),
                        headers,
                        payload,
                        _step5_provider_code(payload),
                    )
        except urllib.error.HTTPError as exc:
            headers=exc.headers or {}
            safe_id=headers.get('x-request-id') or headers.get('X-Request-Id')
            retry_after=_parse_retry_after(headers)
            outcome_fields=dict(status='http_error',status_code=exc.code,request_id=safe_id)
            if retry_after is not None:
                outcome_fields['retry_after']=retry_after
            record_outcome(**outcome_fields)
            code = None
            err_payload = None
            if self._step5_metadata:
                try:
                    if not (300 <= exc.code < 400):
                        code, err_payload = _step5_http_error_payload(exc)
                    self.step5_last_response_metadata = _sanitize_step5_response_metadata(
                        exc.code,
                        headers,
                        err_payload,
                        code,
                    )
                finally:
                    exc.close()
            raise LLMHTTPError(exc.code,safe_id,evidence_id,code,retry_after=retry_after) from None
        except Exception as exc:
            if self._step5_metadata and not isinstance(exc, (OSError, ValueError, http.client.HTTPException)):
                raise
            category=failure_category(exc,phase)
            record_outcome(status='transport_or_response_error',error_type=type(exc).__name__,request_id=request_id,
                           phase=phase,category=category,elapsed_ms=round((time.perf_counter()-start)*1000))
            error_type = LLMTransportError if self._step5_metadata else RuntimeError
            error=error_type('Model transport or response failed: '+type(exc).__name__)
            error.request_id=request_id;error.evidence_id=evidence_id
            error.phase=phase;error.category=category
            raise error from None
        try:
            choice=payload['choices'][0]
            if self._step5_metadata:
                text = choice.get('message', {}).get('content')
                if not isinstance(text, str):
                    text = ""
            else:
                text=choice['message']['content']
            if not isinstance(text,str):raise ValueError('Missing text response')
        except (KeyError,IndexError,TypeError,ValueError,AttributeError):
            if self._step5_metadata:
                choice, text = {}, ""
            else:
                record_outcome(status='invalid_response',request_id=request_id,completion_id=payload.get('id'),usage=payload.get('usage') or {})
                error=ValueError('Invalid model response shape')
                error.request_id=request_id;error.evidence_id=evidence_id
                raise error from None
        usage = payload.get('usage') or {}
        provider_metadata = {}
        if self._step5_metadata:
            if not isinstance(usage, dict):
                usage = {}
            if isinstance(usage, dict) and 'completion_tokens_details' in usage and not isinstance(
                usage['completion_tokens_details'], dict
            ) and usage['completion_tokens_details'] is not None:
                usage['completion_tokens_details'] = {'reasoning_tokens': '<invalid>'}
            code = _step5_provider_code(payload)
            if code is not None:
                provider_metadata["provider_code"] = code
        record_outcome(status='response_received',request_id=request_id,completion_id=payload.get('id'),finish_reason=choice.get('finish_reason'),usage=usage)
        return {'text':text,'evidence_id':evidence_id,'usage':usage,'elapsed_ms':(time.perf_counter()-start)*1000,'model':self.model,
                'finish_reason':choice.get('finish_reason'),'request_id':request_id,'completion_id':payload.get('id'),
                'enable_thinking':self.enable_thinking, **provider_metadata}

def provider(mode='mock',*,budget_gate=None):
    if mode=='mock': return MockLLM()
    if mode=='live': return CompatibleLLM(budget_gate=budget_gate)
    raise ValueError('mode must be mock or live')
