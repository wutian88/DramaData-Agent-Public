"""Explicit, immutable derived Qdrant generations. No embedding/network client.

Install as agent.knowledge.derived. Canonical index protocol is unchanged.
Qdrant local mode has no OS read-only option: query code performs no collection
creation/upsert, but the local client owns its normal lock file.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import time
import uuid

QUERY_START_SECONDS=30
WORKER_MEMORY_BYTES=512*1024**2
BUILD_MAX_SECONDS=1800

def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def qdrant_hashes(directory):
    """Bind closed persistent collection files; only upstream lock is mutable."""
    directory=Path(directory)
    hashes={}
    for path in sorted(directory.rglob('*')):
        if path.is_symlink():raise ValueError('Qdrant data symlink')
        if path.is_file() and path.relative_to(directory).as_posix()!='.lock':
            hashes[path.relative_to(directory).as_posix()]=digest(path)
    if not hashes:raise ValueError('Qdrant persistent files missing')
    return hashes

def rows(path):
    decoder=json.JSONDecoder()
    with Path(path).open(encoding='utf-8') as f:
        buf=f.read(65536).lstrip()
        if not buf.startswith('['):raise ValueError('vector array required')
        buf=buf[1:];need=True;first=True;eof=False
        while True:
            buf=buf.lstrip()
            if not buf and not eof:
                part=f.read(65536);eof=not part;buf+=part;continue
            if buf.startswith(']'):
                if need and not first:raise ValueError('trailing comma')
                if (buf[1:]+f.read()).strip():raise ValueError('trailing JSON')
                return
            if not buf and eof:raise ValueError('incomplete vectors')
            if not need:
                if not buf.startswith(','):raise ValueError('separator missing')
                buf=buf[1:];need=True;continue
            try:row,end=decoder.raw_decode(buf)
            except json.JSONDecodeError:
                if eof or len(buf)>2*1024**2:raise ValueError('invalid vector row') from None
                part=f.read(65536);eof=not part;buf+=part;continue
            yield row
            buf=buf[end:];need=False;first=False

def canonical_meta(directory,expected_embedder):
    from agent.knowledge.validation import validate_index_files
    from agent.knowledge.store import DEFAULTS
    meta=validate_index_files(directory,DEFAULTS)
    if meta['embedder']!=expected_embedder or meta['dimensions']!=768:
        raise ValueError('derived embedder/dimension mismatch')
    return meta

def paths(directory,target):
    directory=Path(directory).resolve();target=Path(target).absolute()
    if target.is_symlink() or any(p.is_symlink() for p in target.parents):
        raise ValueError('derived path symlink')
    if target.name!=directory.name or target==directory or directory.parent in target.parents:
        raise ValueError('derived identity/path mismatch')
    return directory,target

def binding(meta,directory):
    return dict(index_id=meta['index_id'],embedder=meta['embedder'],dimensions=768,
                rows=meta['chunk_count'],source_vectors_sha256=meta['files']['vectors.json'],
                source_manifest_sha256=digest(directory/'manifest.json'))

def _load(directory,target,expected_embedder):
    import numpy as np
    directory,target=paths(directory,target)
    meta=canonical_meta(directory,expected_embedder)
    if not target.is_dir() or not (target/'manifest.json').is_file():
        raise ValueError('explicit derived preparation required')
    if (target/'manifest.json').stat().st_size>1024*1024:raise ValueError('derived manifest size')
    manifest=json.loads((target/'manifest.json').read_bytes())
    if manifest.get('format')!='prepared-qdrant-f32-v1':raise ValueError('derived format mismatch')
    for key,value in binding(meta,directory).items():
        if manifest.get(key)!=value:raise ValueError('derived canonical binding mismatch')
    data=target/'vectors.f32'
    if data.is_symlink() or data.stat().st_size!=meta['chunk_count']*768*4 or digest(data)!=manifest['float32_sha256']:
        raise ValueError('derived float32 integrity mismatch')
    chunks=json.loads((directory/'chunks.json').read_bytes())
    if len(chunks)!=meta['chunk_count'] or len({c['chunk_id'] for c in chunks})!=len(chunks):
        raise ValueError('derived chunk count mismatch')
    vectors=np.memmap(data,dtype='<f4',mode='r',shape=(len(chunks),768))
    if qdrant_hashes(target/'qdrant')!=manifest.get('qdrant_files'):
        raise ValueError('Qdrant persistent file integrity mismatch')
    return chunks,vectors

def _verify(client,chunks,vectors):
    import numpy as np
    from qdrant_client import models
    from agent.knowledge.vector import payload,COLLECTION
    if not client.collection_exists(COLLECTION):raise ValueError('explicit collection preparation required')
    config=client.get_collection(COLLECTION).config.params.vectors
    if not isinstance(config,models.VectorParams) or config.size!=768 or config.distance!=models.Distance.COSINE:
        raise ValueError('vector collection configuration mismatch')
    expected={c['chunk_id']:(i,payload(c)) for i,c in enumerate(chunks)}
    seen=set();offset=None
    while True:
        points,offset=client.scroll(COLLECTION,limit=128,offset=offset,with_payload=True,with_vectors=True)
        for point in points:
            key=point.payload.get('chunk_id')
            if key not in expected or key in seen:raise ValueError('vector key/count mismatch')
            index,want=expected[key]
            if point.payload!=want or str(point.id)!=str(uuid.UUID(key[:32])):
                raise ValueError('vector payload/id mismatch')
            values=np.asarray(point.vector)
            if values.shape!=(768,) or not np.isfinite(values).all() or not np.isfinite(vectors[index]).all() or not np.allclose(values,vectors[index],rtol=0,atol=1e-5):
                raise ValueError('vector value mismatch')
            seen.add(key)
        if offset is None:break
    if seen!=set(expected):raise ValueError('vector count mismatch')

def open_generation(directory,target,expected_embedder):
    """Open existing data and verify every point; NEVER builds missing data."""
    from qdrant_client import QdrantClient,models
    from agent.knowledge.vector import QdrantVectors,COLLECTION
    try:chunks,vectors=_load(directory,target,expected_embedder)
    except (OSError,KeyError,TypeError) as exc:
        raise ValueError('derived preparation missing or integrity mismatch') from exc
    qpath=Path(target)/'qdrant'
    if qpath.is_symlink() or not (qpath/'meta.json').is_file():
        raise ValueError('explicit collection preparation required')
    client=QdrantClient(path=str(qpath),force_disable_check_same_thread=True)
    try:_verify(client,chunks,vectors)
    except BaseException:client.close();raise
    adapter=QdrantVectors.__new__(QdrantVectors)
    adapter.client=client;adapter.models=models;adapter.name=COLLECTION
    return adapter

def prepare_generation(directory,target,*,expected_embedder):
    """Build in private sibling; verify all points before one atomic rename.

    Caller MUST use prepare_index() for the bounded build entry point.
    Failed staging directories are retained for diagnosis; no cache deletion.
    """
    from qdrant_client import QdrantClient,models
    from agent.knowledge.store import atomic_json
    from agent.knowledge.vector import COLLECTION,payload
    directory,target=paths(directory,target)
    meta=canonical_meta(directory,expected_embedder)
    if target.exists():
        adapter=open_generation(directory,target,expected_embedder);adapter.close();return
    target.parent.mkdir(parents=True,exist_ok=True)
    stage=target.with_name('.building-'+uuid.uuid4().hex);stage.mkdir()
    before=binding(meta,directory);count=0
    with (stage/'vectors.f32').open('wb') as out:
        for row in rows(directory/'vectors.json'):
            if not isinstance(row,list) or len(row)!=768 or any(type(v) not in (float,int) or not math.isfinite(v) for v in row):
                raise ValueError('invalid derived vector')
            norm=math.sqrt(sum(v*v for v in row))
            if abs(norm-1)>1e-4:raise ValueError('derived vector normalization mismatch')
            out.write(struct.pack('<768f',*row));count+=1
        out.flush();os.fsync(out.fileno())
    if count<=0 or count!=meta['chunk_count']:raise ValueError('derived vector count mismatch')
    manifest=dict(before,format='prepared-qdrant-f32-v1',float32_sha256=digest(stage/'vectors.f32'))
    atomic_json(stage/'manifest.json',manifest)
    # Private stage has a random name; _load's immutable-name check intentionally
    # applies only to published targets. Build uses the verified source directly.
    import numpy as np
    chunks=json.loads((directory/'chunks.json').read_bytes())
    if len(chunks)!=count or len({c['chunk_id'] for c in chunks})!=count:raise ValueError('chunk count mismatch')
    vectors=np.memmap(stage/'vectors.f32',dtype='<f4',mode='r',shape=(count,768))
    client=QdrantClient(path=str(stage/'qdrant'),force_disable_check_same_thread=True)
    try:
        client.create_collection(COLLECTION,vectors_config=models.VectorParams(size=768,distance=models.Distance.COSINE))
        for start in range(0,count,128):
            client.upsert(COLLECTION,points=[models.PointStruct(id=str(uuid.UUID(c['chunk_id'][:32])),vector=vectors[i].tolist(),payload=payload(c)) for i,c in enumerate(chunks[start:start+128],start)])
        _verify(client,chunks,vectors)
    finally:client.close()
    del vectors
    manifest['qdrant_files']=qdrant_hashes(stage/'qdrant')
    atomic_json(stage/'manifest.json',manifest)
    if binding(canonical_meta(directory,expected_embedder),directory)!=before:raise ValueError('source changed during preparation')
    os.rename(stage,target)  # Never replace a published generation.

def _prepare_worker(pipe,directory,target,version):
    prepare_generation(directory,target,expected_embedder=version)
    pipe.send({'ready':True});pipe.recv()

def prepare_index(store,directory,*,deadline):
    """Explicit build hook before CURRENT activation; deadline is build-start+1800."""
    from agent.knowledge.resources import BoundedWorker
    remaining=min(BUILD_MAX_SECONDS,deadline-time.monotonic())
    if remaining<=0:raise TimeoutError('build deadline exhausted before derived preparation')
    target=store.base/'derived-qdrant-f32'/Path(directory).name
    with BoundedWorker(_prepare_worker,(str(directory),str(target),store.embedder.version),
                       memory_bytes=WORKER_MEMORY_BYTES,start_timeout=remaining):pass

def _query_worker(pipe,directory,target,version):
    adapter=open_generation(directory,target,version)
    try:
        pipe.send({'ready':True})
        while True:
            vector,role,k,as_of=pipe.recv()
            pipe.send(adapter.search(vector,role,k,as_of=as_of))
    finally:adapter.close()

def validate_prepared_index(store,directory):
    """Rollback validation only: never prepare, create or activate data."""
    target=store.base/'derived-qdrant-f32'/Path(directory).name
    adapter=DerivedBoundedVectors(directory,target,store.embedder.version)
    adapter.close()

class DerivedBoundedVectors:
    @property
    def available(self):return self.worker.process.is_alive()
    def __init__(self,directory,target,version):
        from agent.knowledge.resources import BoundedWorker
        self.worker=BoundedWorker(_query_worker,(str(directory),str(target),version),
                                  memory_bytes=WORKER_MEMORY_BYTES,start_timeout=QUERY_START_SECONDS)
    def search(self,vector,role,k,*,timeout=5,as_of=None):
        return self.worker.call((vector,role,k,as_of),timeout=timeout)
    def close(self):self.worker.close()
