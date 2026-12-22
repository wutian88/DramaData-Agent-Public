"""Local FAISS retrieval. Token hashing is deterministic and nonsemantic."""
import hashlib
import re
import numpy as np
import faiss
from metrics.catalog import catalog
from agent.auth import allowed_metric, visible_tables

DIM=256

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

@timed_stage("catalog")
def retrieve(question,principal,k=8,schema_only=False):
    # Filter documents BEFORE constructing/querying index. Unauthorized docs are never embedded.
    docs=[]
    visible=[m for m in catalog.values() if allowed_metric(principal,m['name'])]
    if not schema_only:
        docs += [dict(kind='metric',metric=m['name'],definition=m['definition'],labels=[m['name'],m['display_name'],*m['synonyms']],text=m['name']+' '+m['display_name']+' '+' '.join(m['synonyms'])+' '+m['definition']) for m in visible]
    for table,columns in visible_tables(principal).items():
        docs += [dict(kind='schema',table=table,text=table+' 表字段 '+ ' '.join(sorted(columns)))]
    if not docs: return dict(documents=[],indexed_metrics=[],backend='faiss-token-hash-baseline',excluded_metric_count=len(catalog)-len(visible),indexed_document_count=len(docs))
    index=faiss.IndexFlatIP(DIM)
    index.add(np.stack([embedding(d['text']) for d in docs]))
    scores,ids=index.search(embedding(question)[None,:],min(k,len(docs)))
    found=[dict(docs[int(i)],score=float(s)) for i,s in zip(ids[0],scores[0])]
    lexical=[dict(d,score=1.0,exact_label=True) for d in docs if d.get('kind')=='metric' and any(label.casefold() in question.casefold() for label in d['labels'])]
    seen={d['metric'] for d in lexical}
    found=(lexical+[d for d in found if d.get('metric') not in seen])[:k]
    return dict(documents=found,indexed_metrics=[m['name'] for m in visible] if not schema_only else [],backend='faiss-token-hash-baseline',excluded_metric_count=len(catalog)-len(visible),indexed_document_count=len(docs))


def cache_key(principal,question,warehouse_version):
    # No result/index cache is currently retained. Namespace contract for any future reuse.
    from metrics.catalog import catalog_version
    from agent.auth import policy_version
    return (catalog_version(),policy_version(),principal.user_id,principal.role,warehouse_version,hashlib.sha256(question.encode()).hexdigest())
