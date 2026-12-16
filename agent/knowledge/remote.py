"""User-authorized DashScope embedding only; independent budget, no chat generation."""
import asyncio
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import portalocker
from .ingestion import canonical,sha
from .store import atomic_json

ENDPOINT='https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings'


def local_key(root):
    key=os.getenv('DASHSCOPE_API_KEY') or os.getenv('LLM_API_KEY')
    if key:return key
    for name in ('.env.live','.env'):
        path=Path(root)/name
        if path.is_file():
            for line in path.read_text(encoding='utf-8-sig').splitlines():
                match=re.fullmatch(r'\s*(?:export\s+)?(?:DASHSCOPE_API_KEY|LLM_API_KEY)\s*=\s*(.*?)\s*',line)
                if match and match[1]:return match[1].strip('\"\'')
    raise ValueError('Configure the DashScope API key locally; do not put it in logs')


class DashScopeEmbedding:
    dimensions=256

    def __init__(self,base,api_key=None,transport=None,max_requests=800,max_input_tokens=8_000_000):
        self.base=Path(base).resolve();self.base.mkdir(parents=True,exist_ok=True)
        self.key=api_key or local_key(Path(__file__).resolve().parents[2])
        self.real_network=transport is None
        self.transport=transport or self._transport
        self.config=dict(model='qwen3.7-text-embedding-flash',dimensions=256,encoding_format='float',
                         endpoint=ENDPOINT,input_mode='symmetric-document',version='20261117-v1')
        self.version='dashscope:'+sha(canonical(self.config))
        self.ledger_path=self.base/'embedding_usage.json'
        self.lock_path=self.base/'embedding_usage.lock'
        self.cache_path=self.base/'embedding_cache.sqlite'
        self.limits=dict(max_requests=max_requests,max_input_tokens=max_input_tokens)
        if not isinstance(max_requests,int) or not 1<=max_requests<=800 or not isinstance(max_input_tokens,int) or not 1<=max_input_tokens<=8_000_000:
            raise ValueError('embedding budget must remain finite and within the initial batch cap')
        with portalocker.Lock(str(self.lock_path),timeout=5):
            if not self.ledger_path.exists():
                atomic_json(self.ledger_path,dict(authorization='User: directly switch to paid embedding, 2026-11-17',
                    config_sha256=sha(canonical(self.config)),limits=self.limits,
                    requests=0,known_tokens=0,reserved_unknown_tokens=0,events=[]))
            self._ledger()
            with closing(sqlite3.connect(self.cache_path)) as db:
                db.execute('CREATE TABLE IF NOT EXISTS vectors(key TEXT PRIMARY KEY,vector TEXT NOT NULL)')
                db.commit()

    def _ledger(self):
        ledger=json.loads(self.ledger_path.read_bytes())
        if ledger['limits']!=self.limits or ledger['config_sha256']!=sha(canonical(self.config)):
            raise RuntimeError('embedding ledger configuration mismatch; do not reset the file')
        return ledger

    async def _post(self,body,headers,timeout):
        import httpx
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout,follow_redirects=False) as client:
                async with client.stream('POST',ENDPOINT,json=body,headers=headers) as r:
                    if r.status_code!=200:raise RuntimeError('embedding HTTP status '+str(r.status_code))
                    data=bytearray()
                    async for part in r.aiter_bytes():
                        data.extend(part)
                        if len(data)>1024*1024:raise RuntimeError('embedding response size limit')
                    return json.loads(data)

    def _transport(self,body,headers,timeout):
        if os.getenv('KNOWLEDGE_ALLOW_PAID')!='1':
            raise RuntimeError('Paid embedding is disabled in this process')
        return asyncio.run(self._post(body,headers,timeout))

    def encode(self,texts,*,query=False,timeout=30):
        deadline=time.monotonic()+timeout
        if not texts:return []
        if any(not isinstance(t,str) or not t or len(t)>2048 for t in texts):
            raise ValueError('invalid embedding input length')
        keys=[sha(canonical([self.version,t])) for t in texts]
        result={}
        remaining=max(.001,deadline-time.monotonic())
        with portalocker.Lock(str(self.lock_path),timeout=remaining,check_interval=.01):
            with closing(sqlite3.connect(self.cache_path,timeout=max(0,deadline-time.monotonic()))) as db:
                for key in set(keys):
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise TimeoutError('embedding cache deadline exhausted')
                    db.execute('PRAGMA busy_timeout='+str(max(1,int(remaining*1000))))
                    row=db.execute('SELECT vector FROM vectors WHERE key=?',(key,)).fetchone()
                    if row:result[key]=json.loads(row[0])
                missing=[];seen=set()
                for key,text in zip(keys,texts,strict=True):
                    if key not in result and key not in seen:missing.append((key,text));seen.add(key)
                for offset in range(0,len(missing),10):
                    batch=missing[offset:offset+10]
                    if self.real_network and os.getenv('KNOWLEDGE_ALLOW_PAID')!='1':
                        raise RuntimeError('Paid embedding is disabled in this process')
                    reserve=sum(len(text.encode('utf8'))+32 for _,text in batch)
                    ledger=self._ledger()
                    if ledger['requests']>=self.limits['max_requests'] or ledger['known_tokens']+ledger['reserved_unknown_tokens']+reserve>self.limits['max_input_tokens']:
                        raise RuntimeError('embedding budget exhausted; no request sent')
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise TimeoutError('embedding total deadline exhausted')
                    ledger['requests']+=1;ledger['reserved_unknown_tokens']+=reserve
                    event=dict(request_number=ledger['requests'],timestamp=time.time(),input_hashes=[k for k,_ in batch],
                               count=len(batch),reserved_tokens=reserve,status='reserved')
                    ledger['events'].append(event);atomic_json(self.ledger_path,ledger)
                    body=dict(model=self.config['model'],input=[text for _,text in batch],dimensions=256,encoding_format='float')
                    started=time.monotonic()
                    try:
                        raw=self.transport(body,{'Authorization':'Bearer '+self.key,'Content-Type':'application/json'},min(30,remaining))
                        vectors,tokens,request_id=self._validate(raw,len(batch))
                        if tokens>reserve:raise RuntimeError('embedding usage exceeded conservative reservation')
                    except Exception as exc:
                        event.update(status='failed_unknown_usage',error_type=type(exc).__name__,elapsed_ms=round((time.monotonic()-started)*1000,3))
                        atomic_json(self.ledger_path,ledger)
                        raise RuntimeError('embedding request failed; usage reservation retained; no automatic retry') from None
                    ledger['reserved_unknown_tokens']-=reserve;ledger['known_tokens']+=tokens
                    event.update(status='success',tokens=tokens,request_id=request_id,elapsed_ms=round((time.monotonic()-started)*1000,3))
                    ledger['estimated_cny_at_public_price']=ledger['known_tokens']*.125/1_000_000
                    ledger['free_quota_offset']='unknown; this is not an invoice'
                    atomic_json(self.ledger_path,ledger)
                    for (key,_),vector in zip(batch,vectors,strict=True):
                        result[key]=vector
                    self._cache_batch(db,batch,vectors,deadline)
        return [result[key] for key in keys]

    @staticmethod
    def _cache_batch(db,batch,vectors,deadline):
        # Usage is already durable. A locked optional cache must not consume a fresh budget.
        try:
            for (key,_),vector in zip(batch,vectors,strict=True):
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    db.rollback();return
                db.execute('PRAGMA busy_timeout='+str(max(1,int(remaining*1000))))
                db.execute('INSERT OR REPLACE INTO vectors VALUES (?,?)',(key,json.dumps(vector,separators=(',',':'))))
            remaining=deadline-time.monotonic()
            if remaining<=0:
                db.rollback();return
            db.execute('PRAGMA busy_timeout='+str(max(1,int(remaining*1000))))
            db.commit()
        except sqlite3.OperationalError:
            db.rollback()

    def _validate(self,raw,count):
        if not isinstance(raw,dict) or raw.get('model')!=self.config['model']:raise ValueError('invalid embedding model response')
        usage=raw.get('usage',{});tokens=usage.get('total_tokens')
        if not isinstance(tokens,int) or isinstance(tokens,bool) or tokens<0:raise ValueError('missing embedding token usage')
        data=raw.get('data')
        if not isinstance(data,list) or len(data)!=count or {p.get('index') for p in data if isinstance(p,dict)}!=set(range(count)):
            raise ValueError('embedding index/count mismatch')
        vectors=[]
        for point in sorted(data,key=lambda x:x['index']):
            v=point.get('embedding')
            if not isinstance(v,list) or len(v)!=256 or any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) for x in v):
                raise ValueError('invalid embedding vector')
            norm=math.sqrt(sum(x*x for x in v))
            if not math.isfinite(norm) or norm<=0:raise ValueError('invalid embedding norm')
            vectors.append([x/norm for x in v])
        request_id=raw.get('id')
        if not isinstance(request_id,str) or not re.fullmatch('[A-Za-z0-9_-]{1,128}',request_id):request_id=None
        return vectors,tokens,request_id
