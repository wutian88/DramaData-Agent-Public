"""Read-only query surface, prefiltered BM25 + Qdrant + application RRF."""
from contextlib import contextmanager
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from agent.auth import ROLE_POLICY, allowed_metric, policy_version
from agent.observability import timed_stage
from .embeddings import tokens
from .vector import BoundedQdrantVectors as QdrantVectors,UnavailableVectors
from .effectiveness import current_day,day_number,effective

LOG=logging.getLogger('dramadata.knowledge')


def _env_flag(name, default=False):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().casefold() in {'1', 'true', 'yes', 'on'}


class KnowledgeService:
    def __init__(
        self,
        store,
        vector=None,
        clock=None,
        *,
        reranker=None,
        rerank_enabled=None,
        rerank_max_candidates=20,
        rerank_timeout_seconds=0.5,
        stage2_policy=None,
    ):
        self.store=store
        self.data=store.open()
        self.config=store.config
        remote = getattr(store, 'qdrant', None)
        self._stage2_policy = remote is not None or (
            _env_flag('KNOWLEDGE_STAGE2_POLICY') if stage2_policy is None else bool(stage2_policy)
        )
        self._bound_policy = policy_version() if self._stage2_policy else None
        self._clock=clock or current_day
        self.chunks={c['chunk_id']:c for c in self.data['chunks']}
        if isinstance(rerank_max_candidates,bool) or not isinstance(rerank_max_candidates,int) or rerank_max_candidates<1:
            raise ValueError('rerank_max_candidates must be a positive int')
        timeout_val=float(rerank_timeout_seconds)
        if not math.isfinite(timeout_val) or timeout_val<=0:
            raise ValueError('rerank_timeout_seconds must be finite and > 0')
        self._reranker=reranker
        self._rerank_enabled=_env_flag('KNOWLEDGE_RERANK_ENABLED',False) if rerank_enabled is None else bool(rerank_enabled)
        self._rerank_max_candidates=rerank_max_candidates
        self._rerank_timeout_seconds=timeout_val
        self._lock=threading.RLock()
        self._validation_lock=threading.RLock()
        self._events_lock=threading.Lock()
        self._stopped_validator_requests=0
        from .resources import BoundedWorker
        from .validation import source_validation_worker
        self._validator=BoundedWorker(source_validation_worker,
            (str(store.root),str(store.corpus) if store.corpus else None,store.embedder.version,store.config,str(self.data['path'])),
            memory_bytes=store.config['validation_worker_memory_bytes'])
        prepared=getattr(store.embedder,'prepared_vectors',False)
        self._verify_remote = remote is not None and vector is None
        vector_path=store.base/('derived-qdrant-f32' if prepared else 'qdrant')/self.data['index_id']
        if not prepared:vector_path.parent.mkdir(parents=True,exist_ok=True)
        self._vector_spec = None if vector is not None else dict(
            prepared=prepared, remote=remote, vector_path=vector_path,
            dimensions=store.embedder.dimensions,
            memory_bytes=store.config['vector_worker_memory_bytes'],
            embedder_version=store.embedder.version,
        )
        self._last_vector_recovery = -float('inf')
        try:
            if vector is not None:self.vector=vector
            else:self.vector=self._build_vector()
        except ValueError:
            self._validator.close()
            raise  # Integrity failure is never an availability downgrade.
        except Exception:self.vector=UnavailableVectors()

    def _build_vector(self, start_timeout=None):
        spec=self._vector_spec
        if spec['remote'] is not None:
            st=30 if start_timeout is None else min(30, max(0.001, float(start_timeout)))
            return QdrantVectors(self.data['path'],spec['vector_path'],spec['dimensions'],
                memory_bytes=spec['memory_bytes'],remote=spec['remote'],start_timeout=st)
        if spec['prepared']:
            from .derived import DerivedBoundedVectors
            return DerivedBoundedVectors(self.data['path'],spec['vector_path'],spec['embedder_version'])
        vp = spec['vector_path']
        uninit = (not vp.exists()) or (vp.is_dir() and not vp.is_symlink() and not any(vp.iterdir()))
        default_st = 120 if uninit else 30
        st = default_st if start_timeout is None else min(120, max(0.001, float(start_timeout)))
        return QdrantVectors(self.data['path'],spec['vector_path'],spec['dimensions'],
            memory_bytes=spec['memory_bytes'],start_timeout=st)

    def _maybe_recover_vector(self, timeout=None):
        if getattr(self.vector,'available',True) or self._vector_spec is None:
            return
        now=time.monotonic()
        cooldown=float(self.config.get('vector_recovery_cooldown_seconds',5.0))
        if now-self._last_vector_recovery<cooldown:
            return
        self._last_vector_recovery=now
        old=self.vector
        try:
            rebuilt=self._build_vector(start_timeout=timeout)
        except (ValueError, TimeoutError):
            raise
        except Exception:
            return
        self.vector=rebuilt
        try:old.close()
        except Exception:pass

    def __enter__(self):return self
    def __exit__(self,*args):self.close()
    def close(self):
        with self._validation_lock:
            self._validator.close()
            with self._lock:self.vector.close()

    def _lexical(self,query,role,k,deadline=None,as_of=None):
        day=as_of or self.config['as_of'] or self._clock()
        day_number(day)
        query_tokens=sorted(set(tokens(query)))[:128]
        if not query_tokens:return []
        expression=' OR '.join('"'+t.replace('"','""')+'"' for t in query_tokens)
        path=self.data['path']/'lexical.sqlite'
        deadline=deadline or time.monotonic()+self.config['query_timeout_seconds']
        con=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=max(0,deadline-time.monotonic()))
        con.set_progress_handler(lambda:time.monotonic()>deadline,1000)
        try:
            hits=[(chunk,float(-score)) for chunk,score in con.execute(
                f'SELECT chunk_id,bm25(fts_{role}) AS score FROM fts_{role} '
                f'WHERE fts_{role} MATCH ? AND valid_from<=? AND (valid_to IS NULL OR valid_to>=?) '
                f'ORDER BY score,chunk_id LIMIT ?', (expression,day,day,k))]
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('lexical deadline exhausted')
            con.execute('PRAGMA busy_timeout='+str(max(1,int(remaining*1000))))
            authority=[(chunk,float(-score)) for chunk,score in con.execute(
                f'SELECT chunk_id,bm25(fts_{role}) AS score FROM fts_{role} '
                f"WHERE fts_{role} MATCH ? AND source_type='authoritative' AND valid_from<=? AND (valid_to IS NULL OR valid_to>=?) ORDER BY score,chunk_id LIMIT ?",(expression,day,day,k))]
            seen={chunk for chunk,_ in authority}
            return authority+[(chunk,score) for chunk,score in hits if chunk not in seen]
        finally:con.close()

    def _apply_rerank(self, query, ranked, deadline):
        if not self._rerank_enabled:
            return ranked, dict(enabled=False, applied=False, candidate_count=0, fallback_reason=None), None
        if not ranked:
            return ranked, dict(enabled=True, applied=False, candidate_count=0, fallback_reason=None), None
        if self._reranker is None:
            return ranked, dict(enabled=True, applied=False, candidate_count=0, fallback_reason='rerank_unavailable'), 'rerank_unavailable'

        head = ranked[:self._rerank_max_candidates]
        tail = ranked[self._rerank_max_candidates:]
        allowed_ids = {entry['chunk']['chunk_id'] for entry in head}
        rrf_rank = {entry['chunk']['chunk_id']: idx for idx, entry in enumerate(head)}
        payload = [
            {
                'chunk_id': entry['chunk']['chunk_id'],
                'text': entry['chunk']['text'],
                'source_type': entry['chunk']['source_type'],
                'metric': entry['chunk']['metric'],
                'rrf_score': entry['scores']['rrf'],
            }
            for entry in head
        ]

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ranked, dict(enabled=True, applied=False, candidate_count=len(head), fallback_reason='rerank_timeout'), 'rerank_timeout'
        budget = min(self._rerank_timeout_seconds, remaining)

        box = {}
        done = threading.Event()

        def _invoke():
            try:
                fn = self._reranker.rerank if hasattr(self._reranker, 'rerank') else self._reranker
                box['result'] = fn(query, payload)
            except Exception as exc:
                box['error'] = exc
            finally:
                done.set()

        worker = threading.Thread(target=_invoke, daemon=True)
        worker.start()
        if not done.wait(timeout=budget):
            return ranked, dict(enabled=True, applied=False, candidate_count=len(head), fallback_reason='rerank_timeout'), 'rerank_timeout'
        if 'error' in box:
            return ranked, dict(enabled=True, applied=False, candidate_count=len(head), fallback_reason='rerank_error'), 'rerank_error'

        raw_scores = box.get('result')
        if not isinstance(raw_scores, (list, tuple)) or not raw_scores:
            return ranked, dict(enabled=True, applied=False, candidate_count=len(head), fallback_reason='rerank_invalid_output'), 'rerank_invalid_output'

        score_map = {}
        for item in raw_scores:
            if isinstance(item, dict):
                cid = item.get('chunk_id')
                score = item.get('score')
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                cid, score = item
            else:
                return ranked, dict(enabled=True, applied=False, candidate_count=len(head), fallback_reason='rerank_invalid_output'), 'rerank_invalid_output'
            if not isinstance(cid, str) or cid not in allowed_ids:
                return ranked, dict(enabled=True, applied=False, candidate_count=len(head), fallback_reason='rerank_unknown_candidate'), 'rerank_unknown_candidate'
            if cid in score_map or isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
                return ranked, dict(enabled=True, applied=False, candidate_count=len(head), fallback_reason='rerank_invalid_output'), 'rerank_invalid_output'
            score_map[cid] = float(score)

        # Rerank can reorder candidates only within the same source_type authority tier.
        reordered_head = sorted(
            head,
            key=lambda entry: (
                entry['chunk']['source_type'] != 'authoritative',
                entry['chunk']['chunk_id'] not in score_map,
                -score_map.get(entry['chunk']['chunk_id'], 0.0),
                rrf_rank[entry['chunk']['chunk_id']],
            ),
        )
        combined = reordered_head + tail
        reordered = [
            entry for _, entry in sorted(
                enumerate(combined),
                key=lambda pair: (pair[1]['chunk']['source_type'] != 'authoritative', pair[0]),
            )
        ]
        return reordered, dict(enabled=True, applied=True, candidate_count=len(head), fallback_reason=None), None

    @timed_stage("rag")
    def retrieve(self, query, principal, k=5, *, include_diagnostics=False):
        if principal.role not in ROLE_POLICY or not isinstance(query,str) or not query.strip() or len(query)>self.config['max_query_chars']:
            raise ValueError('invalid knowledge query or principal')
        if not isinstance(k,int) or isinstance(k,bool) or not 1<=k<=self.config['max_k']:
            raise ValueError('invalid retrieval k')
        start=time.monotonic()
        deadline=start+self.config['query_timeout_seconds']
        day=self.config['as_of'] or self._clock()
        day_number(day)
        diag_counts={'lexical_hits':0,'dense_hits':0,'fused_count':0}
        result=dict(status='ok',chunks=[],index_id=self.data['index_id'],degraded=[],prefilter=True,
                    embedding=self.store.embedder.version,
                    rerank=dict(enabled=self._rerank_enabled, applied=False, candidate_count=0, fallback_reason=None))
        if self._stage2_policy and not self._policy_unchanged():
            result.update(status='unavailable', degraded=['permission_invariant_failed'])
            return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        if self._stage2_policy:
            try:
                current = json.loads(self.store._read_pointer())
                if current['index_id'] != self.data['index_id']:
                    raise ValueError('stale knowledge index')
            except (OSError, TypeError, KeyError, ValueError):
                result.update(status='unavailable', degraded=['active_pointer_unavailable'])
                return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        # Never query an index after sources/policy/config have drifted, even in a warm process.
        try:
            if not self._validator.process.is_alive():
                result.update(status='unavailable',degraded=['validation_worker_stopped_restart_required'])
                return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
            acquired=self._validation_lock.acquire(timeout=max(0,deadline-time.monotonic()))
            if not acquired:raise TimeoutError()
            try:
                checked=self._validator.call('validate',timeout=max(.001,deadline-time.monotonic()))
                if checked['index_id']!=self.data['index_id']:raise ValueError('stale knowledge index')
            finally:self._validation_lock.release()
        except TimeoutError:
            result.update(status='unavailable',degraded=['query_timeout'])
            return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        except Exception:
            result.update(status='unavailable',degraded=['source_identity_mismatch'])
            return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        strict = self._stage2_policy
        if strict and self._verify_remote:
            acquired = self._lock.acquire(timeout=max(0, deadline-time.monotonic()))
            try:
                if not acquired:
                    raise TimeoutError('vector integrity check timed out')
                self._maybe_recover_vector(timeout=max(.001, deadline-time.monotonic()))
                self.vector.verify(timeout=max(.001, deadline-time.monotonic()))
            except Exception:
                result.update(status='unavailable', degraded=['vector_integrity_unverified'])
                return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
            finally:
                if acquired:
                    self._lock.release()
        lanes={}
        try:
            lanes['lexical']=self._lexical(query,principal.role,max(k*3,10),deadline=deadline,as_of=day)
            diag_counts['lexical_hits']=len(lanes['lexical'])
        except Exception:
            result['degraded'].append('lexical_unavailable')
            if strict:
                result['status']='unavailable'
                return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        # Reserve time for filtering and returning authorized lexical results.
        dense_deadline = deadline - min(.2, self.config['query_timeout_seconds'] * .2) if strict else deadline
        dense_timed_out = False
        try:
            acquired=self._lock.acquire(timeout=max(0,dense_deadline-time.monotonic()))
            if not acquired:raise TimeoutError()
            try:
                if time.monotonic()>=dense_deadline:raise TimeoutError()
                self._maybe_recover_vector(timeout=max(.001, dense_deadline-time.monotonic()))
                if not getattr(self.vector,'available',True):raise RuntimeError('vector unavailable')
                v=self.store.embedder.encode([query],query=True,timeout=max(.001,dense_deadline-time.monotonic()))[0]
                remaining=dense_deadline-time.monotonic()
                if remaining<=0:raise TimeoutError()
                lanes['dense']=self.vector.search(v,principal.role,max(k*3,10),timeout=remaining,as_of=day)
                diag_counts['dense_hits']=len(lanes['dense'])
            finally:self._lock.release()
        except TimeoutError:
            dense_timed_out = True
            result['degraded'].append('dense_timeout' if strict else 'dense_unavailable')
            if not strict:
                pass
        except Exception:
            result['degraded'].append('dense_unavailable')
            if strict:
                result['status']='unavailable'
                return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        if time.monotonic()>deadline:
            result.update(status='unavailable',degraded=['query_timeout'])
            return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        if not lanes:
            result['status']='unavailable'
            return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        fused={}
        query_terms=set(tokens(query))
        for lane,hits in lanes.items():
            for rank,(chunk_id,score) in enumerate(hits,1):
                c=self.chunks.get(chunk_id)
                # Defense in depth; a backend failing its prefilter is a whole-query refusal.
                if c is None or principal.role not in c['roles'] or c['status']!='current' or not effective(c,day) or (c['metric'] and not allowed_metric(principal,c['metric'])):
                    result.update(status='unavailable',degraded=['permission_invariant_failed'],chunks=[])
                    return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
                if not math.isfinite(score):continue
                if lane=='lexical' and len(query_terms.intersection(tokens(c['text'])))<self.config['min_lexical_overlap']:continue
                if lane=='dense' and score<self.config['dense_min_score']:continue
                entry=fused.setdefault(chunk_id,dict(chunk=c,scores={'rrf':0.0}))
                entry['scores'][lane]=score
                entry['scores']['rrf']+=1/(self.config['rrf_constant']+rank)
        diag_counts['fused_count']=len(fused)
        if strict and dense_timed_out and not fused:
            result['status']='unavailable'
            return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        ranked=sorted(fused.values(),key=lambda x:(x['chunk']['source_type']!='authoritative',
                     -x['scores']['rrf'],x['chunk']['chunk_id']))
        if strict and dense_timed_out:
            result['chunks']=[dict(entry['chunk'],scores=entry['scores'],index_id=self.data['index_id']) for entry in ranked[:k]]
            return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)
        ranked,rerank_meta,rerank_fallback=self._apply_rerank(query,ranked,deadline)
        result['rerank']=rerank_meta
        if rerank_fallback:
            result['degraded'].append(rerank_fallback)
        result['chunks']=[dict(entry['chunk'],scores=entry['scores'],index_id=self.data['index_id']) for entry in ranked[:k]]
        return self._finish(result,start,include_diagnostics=include_diagnostics,diag_counts=diag_counts)

    def _policy_unchanged(self):
        try:
            return policy_version() == self._bound_policy
        except Exception:
            return False

    def _finish(self,result,start,*,include_diagnostics=False,diag_counts=None):
        if self._stage2_policy and result['chunks'] and not self._policy_unchanged():
            result.update(status='unavailable', degraded=['permission_invariant_failed'], chunks=[])
        result['elapsed_ms']=round((time.monotonic()-start)*1000,3)
        with self._events_lock:
            if 'validation_worker_stopped_restart_required' in result['degraded']:
                self._stopped_validator_requests+=1
            stopped_total=self._stopped_validator_requests
        LOG.info(json.dumps(dict(event='knowledge_retrieve',elapsed_ms=result['elapsed_ms'],
                      hits=len(result['chunks']),index_id=result['index_id'],
                      degraded=result['degraded'],status=result['status'],
                      validation_worker_stopped_requests_total=stopped_total),sort_keys=True))
        if include_diagnostics:
            counts=diag_counts or {}
            perm_failed='permission_invariant_failed' in result['degraded']
            result['diagnostics']={
                'status':result['status'],
                'degraded':list(result['degraded']),
                'lexical_hits':0 if perm_failed else int(counts.get('lexical_hits',0)),
                'dense_hits':0 if perm_failed else int(counts.get('dense_hits',0)),
                'fused_count':0 if perm_failed else int(counts.get('fused_count',0)),
                'returned_chunks':len(result['chunks']),
            }
        return result


_configured = None
_configured_key = None
_configured_failed_key = None
_configured_failed_at = -float('inf')
_configured_failed_exc = None
_configure_lock = threading.Lock()
_borrowed = {}
_retired = set()


def _init_retry_cooldown():
    try:
        val = float(os.getenv('KNOWLEDGE_INIT_RETRY_COOLDOWN_SECONDS', '5.0'))
    except ValueError:
        return 5.0
    if not math.isfinite(val):
        return 5.0
    return min(300.0, max(0.0, val))


def _configured_service_locked():
    global _configured, _configured_key, _configured_failed_key, _configured_failed_at, _configured_failed_exc
    from .backends import create_store

    base = Path(os.getenv('KNOWLEDGE_STORE', 'data/knowledge_store')).resolve()
    root = Path(__file__).resolve().parents[2]
    backend = os.getenv('KNOWLEDGE_EMBEDDING', 'gemini')
    index_path = base / {'fake': 'indexes-fake', 'remote': 'indexes', 'gemini': 'indexes-gemini'}.get(backend, 'invalid')
    remote_url = os.getenv('KNOWLEDGE_STAGE2_QDRANT_URL')
    stage2_policy = bool(remote_url) or _env_flag('KNOWLEDGE_STAGE2_POLICY')
    remote_key = os.getenv('KNOWLEDGE_STAGE2_QDRANT_KEY') if remote_url else None
    ca_file = os.getenv('KNOWLEDGE_STAGE2_QDRANT_CA') if remote_url else None
    cur_file = index_path / 'CURRENT.json'
    cur_mtime = cur_file.stat().st_mtime_ns
    cur_bytes = cur_file.read_bytes()
    key = (str(base), backend, cur_bytes, stage2_policy, remote_url, remote_key, ca_file)
    if key != _configured_key:
        fail_key = (key, cur_mtime)
        cooldown = _init_retry_cooldown()
        now = time.monotonic()
        if (
            cooldown > 0
            and _configured_failed_key == fail_key
            and _configured_failed_exc is not None
            and (now - _configured_failed_at) < cooldown
        ):
            exc_cls, exc_msg = _configured_failed_exc
            try:
                rebuilt_exc = exc_cls(exc_msg)
            except TypeError:
                rebuilt_exc = RuntimeError(f'{exc_cls.__name__}: {exc_msg}')
            raise rebuilt_exc
        try:
            store = create_store(backend, base, root)
            replacement = KnowledgeService(store, stage2_policy=True) if stage2_policy else KnowledgeService(store)
        except Exception as exc:
            _configured_failed_key = fail_key
            _configured_failed_at = time.monotonic()
            _configured_failed_exc = (type(exc), str(exc))
            LOG.warning(json.dumps(dict(event='knowledge.init_failed', error_type=type(exc).__name__, backend=backend), sort_keys=True))
            raise
        _configured_failed_key = None
        _configured_failed_at = -float('inf')
        _configured_failed_exc = None
        previous = _configured
        _configured, _configured_key = replacement, key
        if previous is not None:
            if _borrowed.get(previous, 0):
                _retired.add(previous)
            else:
                previous.close()
    return _configured


def close_configured_service():
    global _configured, _configured_key, _configured_failed_key, _configured_failed_at, _configured_failed_exc
    with _configure_lock:
        previous = _configured
        _configured = None
        _configured_key = None
        _configured_failed_key = None
        _configured_failed_at = -float('inf')
        _configured_failed_exc = None
        if previous is not None:
            if _borrowed.get(previous, 0):
                _retired.add(previous)
            else:
                previous.close()


def configured_service():
    with _configure_lock:
        return _configured_service_locked()


@contextmanager
def borrow_configured_service():
    with _configure_lock:
        service = _configured_service_locked()
        _borrowed[service] = _borrowed.get(service, 0) + 1
    try:
        yield service
    finally:
        close = False
        with _configure_lock:
            remaining = _borrowed[service] - 1
            if remaining:
                _borrowed[service] = remaining
            else:
                del _borrowed[service]
                if service in _retired:
                    _retired.remove(service)
                    close = True
        if close:
            service.close()
