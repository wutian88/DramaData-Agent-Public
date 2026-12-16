"""Authorized Gemini corpus prefill; source-bound, finite, resumable and failure-stopping."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import portalocker
from agent.knowledge.ingestion import load_sources,chunk_document,canonical,sha
from agent.knowledge.gemini import (
    DailyQuotaStopped, Deferred, GeminiEmbedding, activate_full_corpus,
    activate_live_scope, atomic_json, check_retry_after, digest,
)

ROOT=Path(__file__).resolve().parents[1]


def code_fingerprints(root):
    root=Path(root)
    files=list((root/'agent'/'knowledge').glob('*.py'))
    files += [root/'scripts'/name for name in ('knowledge.py','gemini_full.py','verify.py','processes.py')]
    files += [root/'agent'/'auth.py']
    return {p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files) if p.is_file()}


def verify_offline_receipt(root,path):
    receipt=json.loads(Path(path).read_bytes())
    if receipt.get('offline_passed') is not True or receipt.get('code_sha256')!=code_fingerprints(root):
        raise RuntimeError('offline verification receipt missing or source code changed')
    return receipt


def require_release(root):
    state=json.loads((Path(root)/'data'/'task_d2'/'gemini_integration_ready.json').read_bytes())
    if state.get('release') is not True:raise RuntimeError('explicit release=true required')


def scope_snapshot(root,base,authorization):
    docs,sources=load_sources(root,Path(base)/'corpus')
    chunks=[c for doc in docs for c in chunk_document(doc,420)]
    texts=list(dict.fromkeys(c['text'] for c in chunks))
    fingerprint=sha(canonical(sources))
    approved=authorization['scope']
    if (fingerprint!=approved['source_manifest_sha256'] or
        sha(canonical([sha(t.encode('utf-8')) for t in texts]))!=approved['ordered_unique_text_hashes_sha256'] or
        len(docs)!=approved['source_documents'] or len(chunks)!=approved['chunks'] or len(texts)!=approved['unique_texts']):
        raise RuntimeError('full corpus scope changed; no request sent')
    if any(not t or len(t.encode('utf-8'))>1984 for t in texts):
        raise RuntimeError('full corpus input admission failed')
    return texts,fingerprint


def synthetic_text_hashes(root,base):
    """Only manifest-registered generated files, excluding catalog/rule projections."""
    docs,_=load_sources(root,Path(base)/'corpus')
    return list(dict.fromkeys(sha(c['text'].encode('utf-8'))
        for doc in docs if doc['path'].startswith('corpus/') for c in chunk_document(doc,420)))


def copy_historical_accounting(stage,destination,authorization):
    """Preserve originals and chain their exact ledger plus an SQLite-consistent cache copy."""
    source=Path(stage)/'authorized_smoke';destination=Path(destination)
    destination.mkdir(parents=True,exist_ok=True)
    with portalocker.Lock(str(source/'gemini_embedding_usage.lock'),timeout=5):
        with portalocker.Lock(str(destination/'gemini_embedding_usage.lock'),timeout=5):
            target=destination/'gemini_embedding_usage.json'
            if target.exists():return
            raw=(source/'gemini_embedding_usage.json').read_bytes()
            if hashlib.sha256(raw).hexdigest()!=authorization['baseline']['ledger_sha256']:
                raise RuntimeError('historical Gemini ledger changed; do not overwrite or reset')
            with closing(sqlite3.connect((source/'gemini_embedding_cache.sqlite').as_uri()+'?mode=ro',uri=True)) as src:
                with closing(sqlite3.connect(destination/'gemini_embedding_cache.sqlite')) as dest:
                    src.backup(dest);dest.commit()
            temp=target.with_suffix('.copy.tmp')
            with temp.open('wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(temp,target)
            atomic_json(destination/'lineage.json',dict(original_ledger=str(source/'gemini_embedding_usage.json'),
                original_ledger_sha256=hashlib.sha256(raw).hexdigest(),originals_preserved=True))


def cache_contains(embedder,texts):
    with closing(sqlite3.connect(embedder.cache_path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        for text in texts:
            key=digest([embedder.version,'RETRIEVAL_DOCUMENT',text])
            row=db.execute('SELECT vector FROM vectors WHERE key=?',(key,)).fetchone()
            if not row:return False
            embedder._vector(json.loads(row[0]))
    return True


def cached_texts(embedder,texts):
    """Validate and inventory existing DOCUMENT rows without issuing requests."""
    wanted={digest([embedder.version,'RETRIEVAL_DOCUMENT',text]):text for text in texts}
    cached=set()
    with closing(sqlite3.connect(embedder.cache_path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        for key,raw in db.execute('SELECT key,vector FROM vectors'):
            if key in wanted:
                embedder._vector(json.loads(raw));cached.add(wanted[key])
    return cached


def halt(embedder):
    with portalocker.Lock(str(embedder.lock_path),timeout=5):
        ledger=embedder._ledger();ledger['halted']=True
        ledger['runner_halt']='failure_or_integrity_error; no automatic retry'
        atomic_json(embedder.ledger_path,ledger)


def fill_cache(texts,embedder,progress_path,validator,*,batch_size=10):
    if type(batch_size) is not int or batch_size not in (10,100):raise ValueError("batch size must be10 or100")
    progress_path=Path(progress_path)
    state = embedder._ledger()
    check_retry_after(state, time.time())
    if state.get('halted'):
        raise RuntimeError('Gemini halted; explicit user-approved resumption required')
    progress={'status':'running','total_unique_texts':len(texts),'completed_unique_texts':0}
    def save():
        state=embedder._ledger()
        progress.update(requests=state['requests'],known_tokens=state['known_tokens'],
                        reserved_unknown_tokens=state['reserved_unknown_tokens'],updated_at=time.time())
        if state.get('halted') and 'retry_after' in state:
            progress['retry_after'] = state['retry_after']
        atomic_json(progress_path,progress)
    try:
        validator()
        existing=cached_texts(embedder,texts)
        missing=[text for text in texts if text not in existing]
        progress['completed_unique_texts']=len(existing)
        save()
        offset=0
        while offset<len(missing):
            size=batch_size
            if batch_size==100:
                state=embedder._ledger()
                remaining=min(state['limits']['max_input_items']-state['quota_units'],
                    (state['limits']['max_input_tokens']-state['known_tokens']-state['reserved_unknown_tokens'])//2048)
                if state['requests']>=state['limits']['max_requests'] or remaining<=0:
                    progress.update(status='paused_total_budget_exhausted');save();return progress
                size=min(size,remaining)
            batch=missing[offset:offset+size]
            while True:
                validator()
                try:
                    timeout = 300 if getattr(embedder, 'retry_transient', False) else 30
                    embedder.encode(batch,query=False,timeout=timeout)
                    if not cache_contains(embedder,batch):
                        raise RuntimeError('successful batch not durable in cache; stop to prevent repeat send')
                    break
                except DailyQuotaStopped as exc:
                    progress.update(status='paused_daily_quota', retry_after=exc.retry_after)
                    save()
                    return progress
                except Deferred as exc:
                    if 'daily' in str(exc):
                        progress.update(status='paused_daily_quota',retry_after_seconds=exc.retry_after)
                        save();return progress
                    if 'clock moved backwards' in str(exc):
                        progress.update(status='paused_clock_skew',reason='clock moved backwards',
                                        retry_after_seconds=exc.retry_after)
                        save();return progress
                    progress.update(status='waiting_rate',retry_after_seconds=exc.retry_after)
                    save()
                    until=time.monotonic()+exc.retry_after+.05
                    while time.monotonic()<until:
                        validator();time.sleep(min(5,max(.001,until-time.monotonic())))
            progress.update(status='running',completed_unique_texts=len(existing)+offset+len(batch))
            progress.pop('retry_after_seconds',None)
            save()
            print(json.dumps(progress,sort_keys=True),flush=True)
            offset+=len(batch)
        progress['status']='corpus_cached';save();return progress
    except Exception:
        progress['status']='stopped'
        try:halt(embedder)
        finally:save()
        raise


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['start','status'])
    parser.add_argument('--batch-size',type=int,choices=[10,100],default=10)
    parser.add_argument('--batch-authorization',type=Path)
    parser.add_argument('--store',default=os.getenv('KNOWLEDGE_STORE', 'data/knowledge_store'))
    parser.add_argument('--stage',default='data/knowledge_store/staging/gemini-embedding')
    args=parser.parse_args();base=Path(args.store).resolve();stage=Path(args.stage).resolve()
    progress=base/'api'/'gemini'/'full_progress.json'
    if args.action=='status':
        print(progress.read_text() if progress.exists() else '{"status":"not_started"}');return
    target = base / 'api' / 'gemini'
    ledger_path = target / 'gemini_embedding_usage.json'
    if ledger_path.is_file():
        existing = json.loads(ledger_path.read_bytes())
        if existing.get('full_authorization'):
            check_retry_after(existing, time.time())
            if existing.get('halted'):
                raise RuntimeError('Gemini halted; explicit user-approved resumption required')
    batch_auth = None
    if args.batch_size==100:
        if not args.batch_authorization:raise RuntimeError('explicit batch100 authorization required')
        batch_auth=json.loads(args.batch_authorization.read_bytes())
        required=dict(approved=True,batch_size=100,full_grant_sha256='eb01934e66d6b0a82ae9bbdd9a7846360a881527a9df41e60692a7a8d4b484a3',max_requests=620,max_input_items=6145,max_input_tokens=12584960,stop_on_failure=True,automatic_retry=False,automatic_shutdown=False)
        if any(batch_auth.get(k)!=v for k,v in required.items()):raise RuntimeError('invalid batch100 authorization')
    require_release(ROOT)
    receipt=verify_offline_receipt(ROOT,stage/'integration_offline_receipt.json')
    authorization=json.loads((stage/'full_corpus_authorization.json').read_bytes())
    texts,fingerprint=scope_snapshot(ROOT,base,authorization)
    copy_historical_accounting(stage,target,authorization)
    activate_full_corpus(target,authorization,text_hashes=[sha(t.encode('utf-8')) for t in texts],
        source_fingerprint=fingerprint,release=True,integration_verified=True,offline_verified=True)
    policy=json.loads((stage/'synthetic_live_scope_approved.json').read_bytes())
    if (digest(policy)!=receipt.get('live_scope_approval_sha256') or
        policy.get('text_hashes')!=synthetic_text_hashes(ROOT,base) or policy.get('source_fingerprint')!=fingerprint):
        raise RuntimeError('synthetic-only live scope differs from verified approval')
    activate_live_scope(target,policy,expected_scope_sha256=receipt['live_scope_approval_sha256'])
    def validate():
        require_release(ROOT)
        verify_offline_receipt(ROOT,stage/'integration_offline_receipt.json')
        return scope_snapshot(ROOT,base,authorization)[1]
    embedder=GeminiEmbedding(target,scope_validator=validate)
    embedder.batch_size=args.batch_size
    embedder.retry_transient = (
        authorization.get('automatic_retry') is True
        and (batch_auth is None or batch_auth.get('automatic_retry') is True)
    )
    try:
        result=fill_cache(texts,embedder,progress,validate,batch_size=args.batch_size)
        if result['status']=='corpus_cached':
            from scripts.processes import run_bounded
            env=dict(os.environ,KNOWLEDGE_ALLOW_PAID='0',KNOWLEDGE_ALLOW_GEMINI='0')
            code=run_bounded([sys.executable,'-m','scripts.knowledge','build','--embedding','gemini','--store',str(base)],
                             cwd=ROOT,env=env,timeout=1800)
            if code:raise RuntimeError('Gemini index finalization failed; cache and budget preserved')
            result['status']='index_built';atomic_json(progress,result)
    except Exception as exc:
        state=embedder._ledger()
        if not state.get('halted'):halt(embedder)
        failure=dict(status='stopped',error_type=type(exc).__name__,requests=state['requests'],
                     known_tokens=state['known_tokens'],reserved_unknown_tokens=state['reserved_unknown_tokens'])
        last_event = state['events'][-1] if state['events'] else {}
        if last_event.get('diagnostic'):
            failure['diagnostic'] = last_event['diagnostic']
        if last_event.get('failure_kind') == 'unsupported_location':
            failure['guidance'] = 'Check network egress'
        if 'retry_after' in state:
            failure['retry_after'] = state['retry_after']
        atomic_json(target/'full_failure.json',failure)
        print(json.dumps(failure,sort_keys=True),flush=True)
        raise SystemExit(1)


if __name__=='__main__':main()
