"""Gemini embedding with explicit scope activation, finite accounting and default-off network.

No global key lookup or provider fallback; old backend behavior is independent.
"""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo

import httpx
import portalocker

ENDPOINT = 'https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:batchEmbedContents'
MODEL = 'models/gemini-embedding-001'
RESPONSE_LIMIT = 1024*1024
MAX_TRANSIENT_RETRIES = 2
MAX_RETRY_WAIT = 120


def safe_http_error(status, raw, secrets, retry_after=None, *, now=None):
    diagnostic = {'http_status':status}
    if status == 429 and retry_after is not None:
        try:
            moment = time.time() if now is None else now
            if retry_after.isascii() and retry_after.isdecimal():
                until = moment + int(retry_after)
            else:
                date = parsedate_to_datetime(retry_after)
                until = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
            if math.isfinite(until):
                diagnostic['retry_after'] = max(moment, until)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    try:
        error=json.loads(raw)['error']
        if not isinstance(error,dict): raise ValueError('invalid error')
    except (ValueError,KeyError,TypeError):
        diagnostic['error_body']='non_json_or_invalid'
        return diagnostic
    value=error.get('status')
    if isinstance(value,str) and re.fullmatch('[A-Z_]{1,64}',value):
        diagnostic['provider_status']=value
    message=error.get('message')
    if isinstance(message,str):
        for secret in secrets:
            if secret: message=message.replace(secret,'[REDACTED]')
        message=re.sub(r'AIza[A-Za-z0-9_-]{20,}', '[REDACTED]', message)
        diagnostic['provider_message']=message[:1024]
    reasons=[]
    details=error.get('details',[])
    if isinstance(details,list):
        for detail in details:
            reason=detail.get('reason') if isinstance(detail,dict) else None
            if isinstance(reason,str) and re.fullmatch('[A-Z_]{1,64}',reason): reasons.append(reason)
            if (status == 429 and isinstance(detail, dict)
                    and detail.get('@type') == 'type.googleapis.com/google.rpc.RetryInfo'):
                delay = detail.get('retryDelay')
                if isinstance(delay, str) and re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,9})?s', delay):
                    moment = time.time() if now is None else now
                    until = moment + float(delay[:-1])
                    diagnostic['retry_after'] = max(diagnostic.get('retry_after', moment), until)
    if reasons: diagnostic['reasons']=reasons
    return diagnostic


class GeminiHTTPError(RuntimeError):
    def __init__(self, diagnostic):
        self.diagnostic=diagnostic
        super().__init__('Gemini HTTP status '+str(diagnostic['http_status']))


class DailyQuotaStopped(RuntimeError):
    def __init__(self, retry_after):
        self.retry_after = retry_after
        super().__init__('Gemini daily quota exhausted')


def _quota_reset(now):
    local = datetime.fromtimestamp(now, ZoneInfo('America/Los_Angeles'))
    tomorrow = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=local.tzinfo)
    return tomorrow.timestamp()


def check_retry_after(ledger, now):
    if ledger.get('halted') and 'retry_after' in ledger:
        retry_at = ledger['retry_after']
        if type(retry_at) not in (float, int) or not math.isfinite(retry_at):
            raise RuntimeError('Gemini halt retry_after is invalid')
        if now < retry_at:
            raise RuntimeError(f'Gemini halted until retry_after; {math.ceil(retry_at - now)} seconds remaining')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def atomic_json(path, value):
    tmp = path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with tmp.open('wb') as f:
            f.write(canonical(value)); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class _OriginalGeminiEmbedding:
    dimensions = 768

    def __init__(self, base, *, transport=None, max_requests=3, max_input_tokens=6144):
        # Small finite draft limits are NOT an authorization to send data.
        for value, cap in [(max_requests, 1000), (max_input_tokens, 12_584_960)]:
            if type(value) is not int or not 1 <= value <= cap:
                raise ValueError('finite Gemini draft budget required')
        self.base = Path(base).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.config = dict(endpoint=ENDPOINT, model=MODEL, dimensions=self.dimensions,
                           input_spec='utf8-verbatim-no-title-task-split-v1',
                           tasks=['RETRIEVAL_DOCUMENT', 'RETRIEVAL_QUERY'], normalization='client-l2-v1')
        self.version = 'gemini:'+digest(self.config)
        self.limits = dict(max_requests=max_requests, max_input_tokens=max_input_tokens)
        self.ledger_path = self.base/'gemini_embedding_usage.json'
        self.lock_path = self.base/'gemini_embedding_usage.lock'
        self.cache_path = self.base/'gemini_embedding_cache.sqlite'
        self.real_network = transport is None
        self.transport = transport if transport is not None else self._transport
        with portalocker.Lock(str(self.lock_path), timeout=1):
            if not self.ledger_path.exists():
                atomic_json(self.ledger_path, dict(config_sha256=digest(self.config), limits=self.limits,
                    authorization='NONE; offline draft', requests=0, quota_units=0,
                    known_tokens=0, reserved_unknown_tokens=0, events=[]))
            self._ledger()
            with closing(sqlite3.connect(self.cache_path)) as db:
                db.execute('CREATE TABLE IF NOT EXISTS vectors(key TEXT PRIMARY KEY, vector TEXT NOT NULL)')
                db.commit()

    def _ledger(self):
        value = json.loads(self.ledger_path.read_bytes())
        if value.get('config_sha256') != digest(self.config) or value.get('limits') != self.limits:
            raise RuntimeError('Gemini ledger configuration mismatch; do not reset')
        for name in ['requests', 'quota_units', 'known_tokens', 'reserved_unknown_tokens']:
            if type(value.get(name)) is not int or value[name] < 0:
                raise RuntimeError('invalid Gemini ledger')
        if not isinstance(value.get('events'), list): raise RuntimeError('invalid Gemini events')
        return value

    def _gate(self):
        if os.getenv('KNOWLEDGE_ALLOW_PAID', '0') != '1' or os.getenv('KNOWLEDGE_ALLOW_GEMINI', '0') != '1':
            raise RuntimeError('Gemini network disabled')
        if self.scope_validator is None:
            raise RuntimeError('current scope source validator required')
        auth=self._ledger().get('full_authorization')
        if not auth:
            raise RuntimeError('Gemini scope activation required')
        live=self._ledger().get('current_live_scope')
        if not live:
            raise RuntimeError('Gemini narrowed synthetic live scope required')
        scope=auth['manifest']['scope']
        if (scope['ordered_unique_text_hashes_sha256']!='603148679619ce3bbb00cc095008d8aa19c8f03949126f1d280bfbe8953aa0b7' or
            scope['source_manifest_sha256']!='d034eca8a6551237670093681c335ca9259bb6bfb1077f7aa8ef020ce0f5bea0'):
            raise RuntimeError('Gemini live scope differs from approved corpus')

    def _read_key(self):
        path = Path(os.getenv('GEMINI_API_KEY_FILE', 'data/knowledge_store/api/gemini.env'))
        lines = path.read_text(encoding='utf-8-sig').splitlines()
        values = [line.split('=', 1)[1].strip() for line in lines if line.startswith('GEMINI_API_KEY=')]
        if len(values) != 1 or not values[0] or any(c.isspace() for c in values[0]):
            raise RuntimeError('Configure the local Gemini key file')
        return values[0]

    async def _post(self, body, headers, timeout):
        self._gate()
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
                async with client.stream('POST', ENDPOINT, json=body, headers=headers) as r:
                    if r.status_code != 200:
                        retry_after = r.headers.get('Retry-After')
                        error_raw=bytearray()
                        async for part in r.aiter_bytes():
                            if len(error_raw)+len(part)>65536:
                                diagnostic = safe_http_error(r.status_code, b'', (), retry_after, now=self.clock())
                                diagnostic['error_body'] = 'size_limit'
                                raise GeminiHTTPError(diagnostic)
                            error_raw.extend(part)
                        secrets=list(headers.values())
                        secrets.extend(p.get('text','') for request in body.get('requests',[])
                                       for p in request.get('content',{}).get('parts',[]))
                        raise GeminiHTTPError(safe_http_error(r.status_code,error_raw,secrets,retry_after,now=self.clock()))
                    raw = bytearray()
                    async for part in r.aiter_bytes():
                        if len(raw)+len(part) > (4*RESPONSE_LIMIT if getattr(self,'batch_size',10)==100 else RESPONSE_LIMIT): raise RuntimeError('Gemini response size limit')
                        raw.extend(part)
                    return json.loads(raw)

    def _transport(self, body, headers, timeout):
        self._gate()
        return asyncio.run(self._post(body, headers, timeout))

    @staticmethod
    def _remaining(deadline):
        value = deadline-time.monotonic()
        if value <= 0: raise TimeoutError('Gemini total deadline exhausted')
        return value

    @staticmethod
    def _vector(v):
        if not isinstance(v, list) or len(v) != 768: raise ValueError('Gemini vector dimension')
        try:
            if any(type(x) not in (int, float) or not math.isfinite(x) for x in v):
                raise ValueError('Gemini vector nonfinite/type')
            norm = math.hypot(*v)
        except OverflowError:
            raise ValueError('Gemini vector overflow') from None
        if not math.isfinite(norm) or norm <= 0: raise ValueError('Gemini zero/invalid norm')
        return [x/norm for x in v]

    def _validate(self, raw, count, reserve):
        if not isinstance(raw, dict) or len(canonical(raw)) > (4*RESPONSE_LIMIT if getattr(self,'batch_size',10)==100 else RESPONSE_LIMIT):
            raise ValueError('Gemini response size/type')
        points = raw.get('embeddings')
        if not isinstance(points, list) or len(points) != count or any(not isinstance(p, dict) for p in points):
            raise ValueError('Gemini response count')
        if any('index' in point and (type(point['index']) is not int or point['index']!=i)
               for i,point in enumerate(points)):
            raise ValueError('Gemini response index alignment')
        vectors = [self._vector(p.get('values')) for p in points]
        tokens = None
        if 'usageMetadata' in raw:
            usage = raw['usageMetadata']
            tokens = usage.get('promptTokenCount') if isinstance(usage, dict) else None
            if type(tokens) is not int or not 0 <= tokens <= reserve:
                raise ValueError('Gemini invalid usage')
        return vectors, tokens

    def _check_budget(self, ledger, requests, count):
        reserve = 2048 * count
        if (ledger['requests'] + requests > self.limits['max_requests']
                or ledger['quota_units'] + count > self.limits['max_input_items']
                or ledger['known_tokens'] + ledger['reserved_unknown_tokens'] + reserve > self.limits['max_input_tokens']):
            raise RuntimeError('Gemini budget exhausted; zero requests sent by this admission')

    def _wait_retry(self, delay, deadline):
        if delay > MAX_RETRY_WAIT or delay >= self._remaining(deadline):
            raise RuntimeError('Gemini retry wait exceeds deadline; halted')
        time.sleep(delay)

    def _request_batch(self, ledger, batch, task, deadline):
        batch_size = getattr(self, 'batch_size', 10)
        reserved = 2048 * len(batch)
        body = {'requests': [dict(model=MODEL, content={'parts': [{'text': text}]},
                taskType=task, outputDimensionality=768) for _, text in batch]}
        for retry in range(MAX_TRANSIENT_RETRIES + 1):
            self._remaining(deadline)
            if self.real_network:
                self._gate()
            self._check_budget(ledger, 1, len(batch))
            if self.scope_validator is not None:
                if self.scope_validator() != ledger.get('current_live_scope', ledger['full_authorization'])['source_fingerprint']:
                    raise RuntimeError('scope source fingerprint changed')
            now = self.clock()
            try:
                self._rate(ledger, len(batch), now)
            except Deferred as exc:
                if retry == 0 or 'minute' not in str(exc):
                    raise
                self._wait_retry(exc.retry_after + .05, deadline)
                now = self.clock()
                self._rate(ledger, len(batch), now)
                if self.scope_validator is not None:
                    if self.scope_validator() != ledger.get('current_live_scope', ledger['full_authorization'])['source_fingerprint']:
                        raise RuntimeError('scope source fingerprint changed')
            remaining = min(30, self._remaining(deadline))
            key = self._read_key() if self.real_network else 'OFFLINE-TEST-NO-KEY'
            day = pacific_day(now)
            ledger['daily_items'][day] = ledger['daily_items'].get(day, 0) + len(batch)
            ledger['requests'] += 1
            ledger['quota_units'] += len(batch)
            ledger['reserved_unknown_tokens'] += reserved
            event = dict(request_number=ledger['requests'], input_hashes=[key for key, _ in batch],
                         task=task, count=len(batch), reserved_tokens=reserved, status='reserved', timestamp=now)
            if batch_size == 100:
                event['minute_policy'] = 'one_batch_per_60s_provider_token_limit'
            ledger['events'].append(event)
            atomic_json(self.ledger_path, ledger)
            response_received = False
            try:
                raw = self.transport(body, {'x-goog-api-key': key, 'Content-Type': 'application/json'}, remaining)
                response_received = True
                self._remaining(deadline)
                vectors, tokens = self._validate(raw, len(batch), reserved)
            except Exception as exc:
                ledger['halted'] = True
                ledger.pop('retry_after', None)
                event.update(status='failed_unknown_usage', error_type=type(exc).__name__)
                kind = 'failure'
                retry_at = None
                if isinstance(exc, GeminiHTTPError):
                    diagnostic = event['diagnostic'] = exc.diagnostic
                    status = diagnostic['http_status']
                    message = diagnostic.get('provider_message', '').casefold()
                    if status == 429:
                        failed_at = self.clock()
                        provider_at = diagnostic.get('retry_after')
                        has_provider_time = (type(provider_at) in (int, float) and math.isfinite(provider_at))
                        if diagnostic.get('provider_status') == 'RESOURCE_EXHAUSTED' and 'per day' in message:
                            kind = 'daily_quota'
                            retry_at = max(_quota_reset(failed_at), provider_at) if has_provider_time else _quota_reset(failed_at)
                        else:
                            if 'per minute' in message or 'RATE_LIMIT_EXCEEDED' in diagnostic.get('reasons', ()):
                                kind = 'transient'
                            retry_at = max(failed_at, provider_at) if has_provider_time else failed_at + 60
                            if kind == 'transient' and self.retry_transient and retry < MAX_TRANSIENT_RETRIES:
                                retry_at = max(failed_at + 2 ** retry, provider_at) if has_provider_time else failed_at + 2 ** retry
                    elif status == 400 and 'user location is not supported' in message:
                        kind = 'unsupported_location'
                    elif 500 <= status <= 599:
                        kind = 'transient'
                elif not response_received and isinstance(
                    exc, (TimeoutError, ConnectionError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
                ):
                    kind = 'transient'
                if retry_at is not None:
                    ledger['retry_after'] = retry_at
                event['failure_kind'] = kind
                atomic_json(self.ledger_path, ledger)
                if kind == 'daily_quota':
                    raise DailyQuotaStopped(retry_at) from None
                if kind == 'unsupported_location':
                    raise RuntimeError('Gemini HTTP 400: User location is not supported; check network egress') from None
                if kind != 'transient' or not self.retry_transient or retry >= MAX_TRANSIENT_RETRIES:
                    raise RuntimeError('Gemini request failed; reservation retained; halted') from None
                delay = 2 ** retry
                if retry_at is not None:
                    delay = max(delay, retry_at - self.clock())
                self._wait_retry(delay, deadline)
                continue
            if retry:
                ledger['halted'] = False
                ledger.pop('retry_after', None)
            if tokens is None:
                event.update(status='success_unknown_usage')
            else:
                ledger['reserved_unknown_tokens'] -= reserved
                ledger['known_tokens'] += tokens
                event.update(status='success', tokens=tokens)
            atomic_json(self.ledger_path, ledger)
            return vectors

    def encode(self, texts, *, query=False, timeout=30):
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Gemini timeout must be finite positive')
        deadline = time.monotonic()+timeout
        if not isinstance(texts, (list, tuple)) or type(query) is not bool: raise ValueError('invalid Gemini inputs')
        if not texts: return []
        # Byte bound is a local conservative admission rule, NOT measured tokenizer usage.
        if any(not isinstance(t, str) or not t or len(t.encode('utf-8')) > 1984 for t in texts):
            raise ValueError('Gemini input byte limit')
        task = 'RETRIEVAL_QUERY' if query else 'RETRIEVAL_DOCUMENT'
        keys = [digest([self.version, task, text]) for text in texts]
        result = {}
        try:
            with portalocker.Lock(str(self.lock_path), timeout=self._remaining(deadline), check_interval=.005):
                self._remaining(deadline)
                with closing(sqlite3.connect(self.cache_path, timeout=self._remaining(deadline))) as db:
                    for key in dict.fromkeys(keys):
                        db.execute('PRAGMA busy_timeout='+str(max(1, int(self._remaining(deadline)*1000))))
                        row = db.execute('SELECT vector FROM vectors WHERE key=?', (key,)).fetchone()
                        if row: result[key] = self._vector(json.loads(row[0]))
                    missing = list(dict((k, t) for k, t in zip(keys, texts, strict=True) if k not in result).items())
                    if missing:
                        if self.real_network: self._gate()
                        ledger = self._ledger()
                        self._check_scope(ledger, missing, task)
                        check_retry_after(ledger, self.clock())
                        if ledger.get('halted') or any(e['status']=='reserved' for e in ledger['events'][6:]):
                            raise RuntimeError('Gemini halted after failure or interrupted request')
                        # Reserve the model's full per-input token capacity. Count each item
                        # as a quota unit until actual batch RPD accounting is verified.
                        batch_size = getattr(self, "batch_size", 10)
                        requests = (len(missing)+batch_size-1)//batch_size
                        self._check_budget(ledger, requests, len(missing))
                    for offset in range(0, len(missing), getattr(self, "batch_size", 10)):
                        batch = missing[offset:offset+getattr(self, "batch_size", 10)]
                        vectors = self._request_batch(ledger, batch, task, deadline)
                        for (k, _), vector in zip(batch, vectors, strict=True): result[k] = vector
                        # Durable budget precedes optional cache. Never retry a successful
                        # network operation merely because an optional cache write failed.
                        try:
                            for (k, _), vector in zip(batch, vectors, strict=True):
                                db.execute('PRAGMA busy_timeout='+str(max(1, int(self._remaining(deadline)*1000))))
                                db.execute('INSERT OR REPLACE INTO vectors VALUES (?,?)', (k, canonical(vector).decode()))
                            self._remaining(deadline); db.commit()
                        except (sqlite3.OperationalError, TimeoutError): db.rollback()
        except portalocker.exceptions.LockException:
            raise TimeoutError('Gemini lock deadline exhausted') from None
        return [result[k] for k in keys]

LIMITS={'max_requests':620,'max_input_tokens':12584960,'max_input_items':6145}

def pacific_day(now):
    return datetime.fromtimestamp(now,ZoneInfo('America/Los_Angeles')).date().isoformat()

class Deferred(RuntimeError):
    def __init__(self,message,retry_after):
        super().__init__(message);self.retry_after=retry_after


def activate_full_corpus(base,manifest,*,text_hashes,source_fingerprint,release=False,
                         integration_verified=False,offline_verified=False,now=None):
    """Explicit one-time migration of original smoke ledger. Never creates/reset accounting.

    Caller supplies a verified source fingerprint and ordered hashes recomputed from
    the current source projection, never from an unverified inventory alone.
    """
    if release is not True or integration_verified is not True or offline_verified is not True:
        raise RuntimeError('release, integration and offline verification required')
    if (manifest.get('approved') is not True or manifest.get('task')!='RETRIEVAL_DOCUMENT' or
        type(manifest.get('automatic_retry')) is not bool or manifest.get('stop_on_failure') is not True or
        manifest.get('additional_limits')!={'http_requests':614,'input_items':6139,'reserved_input_tokens':12572672} or
        manifest.get('cumulative_limits')!={'http_requests':620,'reserved_input_tokens':12584960} or
        manifest.get('batch_size')!=10 or manifest.get('dimensions')!=768 or
        manifest.get('endpoint')!=ENDPOINT or manifest.get('model')!='gemini-embedding-001'):
        raise RuntimeError('invalid approved manifest')
    scope=manifest['scope']
    if (len(text_hashes)!=6139 or len(set(text_hashes))!=6139 or
        any(not isinstance(h,str) or not re.fullmatch('[0-9a-f]{64}',h) for h in text_hashes) or
        digest(text_hashes)!=scope['ordered_unique_text_hashes_sha256'] or
        source_fingerprint!=scope['source_manifest_sha256']):
        raise RuntimeError('scope fingerprints changed')
    base=Path(base);path=base/'gemini_embedding_usage.json'
    grant=digest(manifest)
    with portalocker.Lock(str(base/'gemini_embedding_usage.lock'),timeout=2,check_interval=.01):
        raw=path.read_bytes();s=json.loads(raw)
        if s.get('full_authorization'):
            if (s['full_authorization']['sha256']!=grant or s['full_authorization']['text_hashes']!=list(text_hashes) or
                s['limits']!=LIMITS):raise RuntimeError('full grant cannot be reset or reused')
            return s['full_authorization']
        if hashlib.sha256(raw).hexdigest()!=manifest['baseline']['ledger_sha256']:
            raise RuntimeError('baseline ledger SHA mismatch')
        if s.get('config_sha256')!='923a985b427567acda860a069360caa8471b5371cb5e41ff16e5b64f421d1f7e':
            raise RuntimeError('historical configuration mismatch')
        if (s['requests']!=6 or s['quota_units']!=6 or s['known_tokens']!=0 or
            s['reserved_unknown_tokens']!=12288 or s['limits']!={'max_requests':6,'max_input_tokens':12288} or
            len(s['events'])!=6 or any(e['request_number']!=i+1 or e['count']!=1 or
              e['reserved_tokens']!=2048 or e['status'] not in ('failed_unknown_usage','success_unknown_usage')
              for i,e in enumerate(s['events']))):raise RuntimeError('historical baseline mismatch')
        clock=time.time() if now is None else now
        s['full_authorization']={'sha256':grant,'manifest':manifest,'text_hashes':list(text_hashes),
                                'source_fingerprint':source_fingerprint,'activated_at':clock}
        s['limits']=dict(LIMITS);s['halted']=False;s['daily_items']={pacific_day(clock):6}
        s.setdefault('budget_extensions',[]).append({'kind':'full_corpus','grant_sha256':grant,
            'prior_ledger_sha256':hashlib.sha256(raw).hexdigest(),'limits':dict(LIMITS)})
        atomic_json(path,s)
        return s['full_authorization']


class GeminiEmbedding(_OriginalGeminiEmbedding):
    """Original cache identity and accounting, finite full-corpus scope and quota caps.

    Existing successful smoke query cache is readable. New query sends are forbidden.
    The lock is held through reserve, send, settlement and cache commit across processes.
    """
    prepared_vectors = True

    def __init__(self,base,*,transport=None,clock=time.time,scope_validator=None):
        self.clock=clock
        self.scope_validator=scope_validator
        self.retry_transient = False
        # Parent validates our overridden _ledger rather than creating a replacement.
        if not (Path(base)/'gemini_embedding_usage.json').is_file():
            raise RuntimeError('original Gemini ledger required; explicit migration first')
        super().__init__(base,transport=transport,max_requests=620,max_input_tokens=12584960)

    def _ledger(self):
        value=json.loads(self.ledger_path.read_bytes())
        if value.get('config_sha256')!=digest(self.config) or value.get('limits')!=LIMITS:
            raise RuntimeError('Gemini ledger configuration mismatch; explicit migration required')
        if not value.get('full_authorization'):raise RuntimeError('full scope not activated')
        auth=value['full_authorization']
        if digest(auth['manifest'])!=auth['sha256'] or digest(auth['text_hashes'])!=auth['manifest']['scope']['ordered_unique_text_hashes_sha256']:
            raise RuntimeError('invalid authorization integrity')
        live=value.get('current_live_scope')
        if live is not None:
            payload={k:v for k,v in live.items() if k!='sha256'}
            if (digest(payload)!=live.get('sha256') or live.get('approved') is not True or
                live.get('policy')!='synthetic_only' or live.get('full_grant_sha256')!=auth['sha256'] or
                not set(live.get('text_hashes',[]))<=set(auth['text_hashes'])):
                raise RuntimeError('invalid narrowed live scope integrity')
        self.limits=dict(LIMITS)
        for k in ('requests','quota_units','known_tokens','reserved_unknown_tokens'):
            if type(value.get(k)) is not int or value[k]<0:raise RuntimeError('invalid Gemini ledger')
        if not isinstance(value.get('events'),list):raise RuntimeError('invalid Gemini events')
        return value

    def _check_scope(self,ledger,missing,task):
        allowed=set(ledger.get('current_live_scope',ledger['full_authorization'])['text_hashes'])
        if task!='RETRIEVAL_DOCUMENT' or any(hashlib.sha256(t.encode('utf-8')).hexdigest() not in allowed for _,t in missing):
            raise RuntimeError('Gemini document-only scope violation')

    def _rate(self,s,count,now):
        if type(now) not in (int,float) or not math.isfinite(now):raise ValueError('invalid clock')
        # Reservations, including failed/unknown usage, remain charged for the window.
        activation=s['full_authorization']['activated_at']
        events=s['events'][6:]
        if now<activation or any(e['timestamp']>now for e in events):
            raise Deferred('clock moved backwards',60.)
        recent=[e for e in events if now-60<e['timestamp']<=now]
        baseline=12288 if now<activation+60 else 0
        if getattr(self, 'batch_size', 10)==100:
            # No fabricated tokenizer counts: total-budget reservations stay 2048/item.
            # Provider enforces TPM; each attempt still has to pass this minute gate.
            if recent or baseline:
                newest=max([e['timestamp'] for e in recent]+([activation] if baseline else []))
                raise Deferred('minute quota deferred',max(.001,newest+60-now))
        elif len(recent)+1+(6 if baseline else 0)>100 or sum(e['reserved_tokens'] for e in recent)+baseline+count*2048>30000:
            oldest=min([e['timestamp'] for e in recent]+([activation] if baseline else []))
            raise Deferred('minute quota deferred',max(.001,oldest+60-now))
        override=s.get('daily_quota_override',{})
        provider_daily=(isinstance(override,dict) and override.get('approved') is True and
            override.get('mode')=='provider_until_error' and
            override.get('full_grant_sha256')==s['full_authorization']['sha256'])
        if not provider_daily and s['daily_items'].get(pacific_day(now),0)+count>1000:
            raise Deferred('daily quota deferred',max(.001,_quota_reset(now)-now))


def _control_state(base):
    """Read-only integrity checks shared by explicit ledger control operations."""
    path=Path(base)/'gemini_embedding_usage.json'
    raw=path.read_bytes();state=json.loads(raw)
    auth=state.get('full_authorization',{})
    if (state.get('limits')!=LIMITS or
        state.get('config_sha256')!='923a985b427567acda860a069360caa8471b5371cb5e41ff16e5b64f421d1f7e' or
        digest(auth.get('manifest'))!=auth.get('sha256') or
        digest(auth.get('text_hashes'))!=auth.get('manifest',{}).get('scope',{}).get('ordered_unique_text_hashes_sha256')):
        raise RuntimeError('ledger control integrity mismatch')
    return path,raw,state


def resume_after_reset(base,approval_path,*,expected_approval_sha256,now=None):
    """Explicit user-approved recovery of one matching HTTP429 after Pacific reset.

    approval_path is a newly approved JSON file, whose canonical digest the caller
    pins separately. Required fields: approved, action=resume_after_pacific_reset,
    user_reply, full_grant_sha256, expected_failed_request,
    expected_failed_event_sha256, not_before (timezone-aware ISO), cumulative_limits.
    This never sends requests, changes limits, refunds usage or edits old events.
    Each approval can clear exactly its referenced failure once.
    """
    approval=json.loads(Path(approval_path).read_bytes())
    if (digest(approval)!=expected_approval_sha256 or approval.get('approved') is not True or
        approval.get('action')!='resume_after_pacific_reset' or not isinstance(approval.get('user_reply'),str) or
        not approval['user_reply'].strip() or approval.get('cumulative_limits')!=LIMITS):
        raise RuntimeError('invalid user-approved resumption file')
    moment=time.time() if now is None else now
    if type(moment) not in (int,float) or not math.isfinite(moment):raise RuntimeError('invalid resume time')
    try:
        not_before=datetime.fromisoformat(approval['not_before'])
        if not_before.tzinfo is None:raise ValueError('timezone required')
        not_before=not_before.timestamp()
    except (KeyError,TypeError,ValueError,OverflowError):raise RuntimeError('invalid approval reset time') from None
    with portalocker.Lock(str(Path(base)/'gemini_embedding_usage.lock'),timeout=2,check_interval=.01):
        path,raw,state=_control_state(base)
        check_retry_after(state, moment)
        events=state.get('events',[]);last=events[-1] if events else {}
        expected=approval.get('expected_failed_request')
        if (type(expected) is not int or state.get('halted') is not True or
            state.get('requests')!=expected or last.get('request_number')!=expected or
            last.get('status')!='failed_unknown_usage' or last.get('diagnostic',{}).get('http_status')!=429 or
            digest(last)!=approval.get('expected_failed_event_sha256') or
            approval.get('full_grant_sha256')!=state['full_authorization']['sha256'] or
            any(e.get('status')=='reserved' for e in events) or
            any(e.get('approval_sha256')==expected_approval_sha256 for e in state.get('resume_events',[]))):
            raise RuntimeError('resumption failure/grant no longer matches')
        failed_at=last.get('timestamp')
        if type(failed_at) not in (int,float) or not math.isfinite(failed_at):raise RuntimeError('failure timestamp missing')
        reset=_quota_reset(failed_at)
        if moment < reset:raise RuntimeError('Pacific quota reset has not occurred')
        shanghai = datetime.fromtimestamp(reset, timezone(timedelta(hours=8)))
        shanghai_cutoff = shanghai.replace(hour=16, minute=0, second=0, microsecond=0).timestamp()
        earliest = max(shanghai_cutoff, not_before)
        if moment < earliest:
            raise RuntimeError(f'Gemini resumption window has not opened; {math.ceil(earliest - moment)} seconds remaining')
        receipt=dict(approval_sha256=expected_approval_sha256,approval=approval,
            failed_request=expected,failed_event_sha256=digest(last),timestamp=moment,
            prior_ledger_sha256=hashlib.sha256(raw).hexdigest(),pacific_day=pacific_day(moment))
        state.setdefault('resume_events',[]).append(receipt)
        state['halted']=False;state.pop('control_reason',None);state.pop('retry_after',None)
        atomic_json(path,state)
        return receipt


def activate_live_scope(base,scope,*,expected_scope_sha256):
    """Explicit narrower synthetic-only send policy; cache identity is unchanged.

    Caller verifies provenance of every raw UTF8 text hash and recomputes the
    narrower source fingerprint. The subset must belong to the original grant.
    Real requests require this policy. Cached authority vectors remain readable.
    """
    if (digest(scope)!=expected_scope_sha256 or scope.get('approved') is not True or
        scope.get('policy')!='synthetic_only' or not isinstance(scope.get('user_reply'),str) or
        not scope['user_reply'].strip() or not isinstance(scope.get('source_fingerprint'),str) or
        not re.fullmatch('[0-9a-f]{64}',scope['source_fingerprint'])):
        raise RuntimeError('invalid approved live scope')
    hashes=scope.get('text_hashes')
    if (not isinstance(hashes,list) or not hashes or any(not isinstance(h,str) or not re.fullmatch('[0-9a-f]{64}',h) for h in hashes) or
        len(set(hashes))!=len(hashes)):raise RuntimeError('invalid live scope text hashes')
    with portalocker.Lock(str(Path(base)/'gemini_embedding_usage.lock'),timeout=2,check_interval=.01):
        path,raw,state=_control_state(base);auth=state['full_authorization']
        if scope.get('full_grant_sha256')!=auth['sha256'] or not set(hashes)<=set(auth['text_hashes']):
            raise RuntimeError('live scope must be a subset of the original full grant')
        record=dict(scope,sha256=expected_scope_sha256)
        if state.get('current_live_scope')==record:return record
        state.setdefault('scope_events',[]).append(dict(scope=record,prior_ledger_sha256=hashlib.sha256(raw).hexdigest()))
        state['current_live_scope']=record
        atomic_json(path,state)
        return record
