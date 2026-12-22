"""Qdrant adapter. Each lane applies payload filter before ranking; no fusion prefetch."""
import math
import ssl
import uuid
from .effectiveness import current_day,day_number

COLLECTION='knowledge_effective_v2'


def payload(chunk):
    return dict(chunk_id=chunk['chunk_id'],roles=chunk['roles'],status=chunk['status'],
        valid_from_day=day_number(chunk.get('valid_from','0001-01-01')),
        valid_to_day=day_number(chunk.get('valid_to') or '9999-12-31'))


class QdrantVectors:
    available=True
    def __init__(self, chunks, vectors, dimensions, path=None, url=None, *, api_key=None, ca_file=None, collection=COLLECTION, create=True):
        from qdrant_client import QdrantClient, models
        self.models=models
        if url:
            self.client = QdrantClient(**qdrant_http_options(url, api_key, ca_file))
        elif path:
            self.client = QdrantClient(path=str(path), force_disable_check_same_thread=True)
        else:
            self.client = QdrantClient(':memory:')
        self.name=collection
        try:
            if not self.client.collection_exists(self.name):
                if not create:
                    raise ValueError('vector collection missing')
                self.client.create_collection(self.name,vectors_config=models.VectorParams(size=dimensions,distance=models.Distance.COSINE))
                for start in range(0,len(chunks),128):
                    self.client.upsert(self.name,points=[models.PointStruct(
                        id=str(uuid.UUID(c['chunk_id'][:32])),vector=v,
                        payload=payload(c))
                        for c,v in zip(chunks[start:start+128],vectors[start:start+128],strict=True)],wait=True)
            if url or not create:
                self.verify(chunks, vectors, dimensions)
            else:
                self._validate(chunks, vectors)
        except Exception:
            self.client.close()
            raise

    def verify(self, chunks, vectors, dimensions):
        parameters = self.client.get_collection(self.name).config.params.vectors
        if (
            not isinstance(parameters, self.models.VectorParams) or parameters.size != dimensions
            or parameters.distance != self.models.Distance.COSINE
        ):
            raise ValueError('vector collection parameters mismatch')
        self._validate(chunks, vectors)

    def _validate(self, chunks, vectors):
        expected={c['chunk_id']:(c,v) for c,v in zip(chunks,vectors,strict=True)}
        seen=set()
        offset=None
        while True:
            points,offset=self.client.scroll(self.name,limit=128,offset=offset,with_payload=True,with_vectors=True)
            for point in points:
                key=(point.payload or {}).get('chunk_id')
                if key not in expected or key in seen or str(point.id)!=str(uuid.UUID(key[:32])):
                    raise ValueError('vector integrity mismatch')
                chunk,vector=expected[key]
                seen.add(key)
                if point.payload!=payload(chunk):
                    raise ValueError('vector payload integrity mismatch')
                if not isinstance(point.vector,list) or len(point.vector)!=len(vector) or any(
                    not math.isfinite(a) or abs(a-b)>1e-5 for a,b in zip(point.vector,vector,strict=True)
                ):
                    raise ValueError('vector values integrity mismatch')
            if offset is None:
                break
        if seen!=set(expected):
            raise ValueError('vector count integrity mismatch')

    def search(self, vector, role, k,*,as_of=None):
        m=self.models
        day=day_number(as_of or current_day())
        response=self.client.query_points(self.name,query=vector,
            query_filter=m.Filter(must=[m.FieldCondition(key='roles',match=m.MatchValue(value=role)),
                                       m.FieldCondition(key='status',match=m.MatchValue(value='current')),
                                       m.FieldCondition(key='valid_from_day',range=m.Range(lte=day)),
                                       m.FieldCondition(key='valid_to_day',range=m.Range(gte=day))]),
            limit=k,with_payload=True,with_vectors=False)
        return [(p.payload['chunk_id'],float(p.score)) for p in response.points]

    def close(self):
        self.client.close()


class UnavailableVectors:
    available=False
    def search(self,*args,**kwargs):raise RuntimeError('vector backend unavailable')
    def close(self):pass


def _vector_worker(pipe,directory,path,dimensions,remote=None):
    import json
    from pathlib import Path
    directory=Path(directory)
    chunks=json.loads((directory/'chunks.json').read_bytes())
    vectors=json.loads((directory/'vectors.json').read_bytes())
    if remote is None:
        vector=QdrantVectors(chunks,vectors,dimensions,path=path)
    else:
        vector=QdrantVectors(chunks,vectors,dimensions,
                             **stage2_qdrant_options(remote),
                             collection=stage2_collection(directory.name),create=False)
    pipe.send({'ready':True})
    try:
        while True:
            message=pipe.recv()
            if message == 'verify':
                vector.verify(chunks, vectors, dimensions)
                pipe.send(True)
                continue
            query,role,k,as_of=message
            pipe.send(vector.search(query,role,k,as_of=as_of))
    finally:vector.close()


def stage2_qdrant_options(remote):
    url, api_key, *ca = remote
    return dict(url=url, api_key=api_key, ca_file=ca[0] if ca else None)


def qdrant_http_options(url, api_key, ca_file):
    options = dict(url=url, api_key=api_key, timeout=4, check_compatibility=False, trust_env=False)
    if ca_file:
        options['verify'] = ssl.create_default_context(cafile=ca_file)
    return options


def stage2_collection(identity):
    return 'dramadata_' + identity


class BoundedQdrantVectors:
    """The native path backend lives in a killable process, never a timeout-only thread."""

    @property
    def available(self):return self.worker.process.is_alive()

    def __init__(self,directory,path,dimensions,*,memory_bytes=512*1024**2,worker_target=None,remote=None,start_timeout=30):
        from .resources import BoundedWorker
        args = (str(directory), str(path), dimensions)
        if remote is not None:
            args += (remote,)
        self.worker=BoundedWorker(worker_target or _vector_worker,
            args,memory_bytes=memory_bytes,start_timeout=start_timeout)

    def search(self,vector,role,k,*,timeout=5,as_of=None):
        return self.worker.call((vector,role,k,as_of),timeout=timeout)

    def verify(self, *, timeout):
        if self.worker.call('verify', timeout=timeout) is not True:
            raise ValueError('vector collection verification failed')

    def close(self):self.worker.close()
