"""Local FAISS retrieval. Token hashing is deterministic and nonsemantic."""
import hashlib
import re
import threading
import numpy as np
import faiss
from metrics.catalog import catalog, catalog_version
from agent.auth import allowed_metric, policy_version, visible_tables

DIM=256
_INDEX_CACHE = {}
_INDEX_CACHE_LOCK = threading.Lock()

def embedding(text):
    vector=np.zeros(DIM,dtype='float32')
    text=text.casefold()
    tokens=re.findall(r'[a-z_][a-z_0-9]*|[\u4e00-\u9fff]',text)
    tokens += [text[i:i+2] for i in range(len(text)-1)]
    for token in tokens:
        digest=hashlib.sha256(token.encode()).digest()
        vector[int.from_bytes(digest[:4],'little')%DIM]+=1
    norm=np.linalg.norm(vector)
    return vector/norm if norm else vector

from agent.observability import timed_stage

def _cached_index(principal, schema_only):
    # Filter documents BEFORE constructing/querying index. Unauthorized docs are never embedded.
    c_ver = catalog_version()
    p_ver = policy_version()
    # Include embedding function object so tests monkeypatching module.embedding still observe calls.
    key = (c_ver, p_ver, principal.role, bool(schema_only), embedding)
    with _INDEX_CACHE_LOCK:
        cached = _INDEX_CACHE.get(key)
        if cached is not None:
            return cached
    visible = [m for m in catalog.values() if allowed_metric(principal, m['name'])]
    docs = []
    if not schema_only:
        docs += [dict(kind='metric', metric=m['name'], definition=m['definition'], labels=[m['name'], m['display_name'], *m['synonyms']], text=m['name'] + ' ' + m['display_name'] + ' ' + ' '.join(m['synonyms']) + ' ' + m['definition']) for m in visible]
    for table, columns in visible_tables(principal).items():
        docs += [dict(kind='schema', table=table, text=table + ' 表字段 ' + ' '.join(sorted(columns)))]
    index = None
    if docs:
        index = faiss.IndexFlatIP(DIM)
        index.add(np.stack([embedding(d['text']) for d in docs]))
    entry = (docs, [m['name'] for m in visible] if not schema_only else [], len(catalog) - len(visible), index)
    with _INDEX_CACHE_LOCK:
        if len(_INDEX_CACHE) >= 32:
            _INDEX_CACHE.clear()
        _INDEX_CACHE[key] = entry
    return entry

@timed_stage("catalog")
def retrieve(question,principal,k=8,schema_only=False):
    docs, indexed_metrics, excluded_count, index = _cached_index(principal, schema_only)
    if not docs: return dict(documents=[],indexed_metrics=[],backend='faiss-token-hash-baseline',excluded_metric_count=excluded_count,indexed_document_count=0)
    scores,ids=index.search(embedding(question)[None,:],min(k,len(docs)))
    found=[dict(docs[int(i)],score=float(s)) for i,s in zip(ids[0],scores[0])]
    lexical=[dict(d,score=1.0,exact_label=True) for d in docs if d.get('kind')=='metric' and any(label.casefold() in question.casefold() for label in d['labels'])]
    seen={d['metric'] for d in lexical}
    found=(lexical+[d for d in found if d.get('metric') not in seen])[:k]
    return dict(documents=found,indexed_metrics=list(indexed_metrics),backend='faiss-token-hash-baseline',excluded_metric_count=excluded_count,indexed_document_count=len(docs))


def cache_key(principal,question,warehouse_version):
    # No result/index cache is currently retained. Namespace contract for any future reuse.
    from metrics.catalog import catalog_version
    from agent.auth import policy_version
    return (catalog_version(),policy_version(),principal.user_id,principal.role,warehouse_version,hashlib.sha256(question.encode()).hexdigest())
