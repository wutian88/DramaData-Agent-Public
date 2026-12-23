"""Qdrant adapter. Each lane applies payload filter before ranking; no fusion prefetch."""
import math
import os
import shutil
import ssl
import uuid
from pathlib import Path
from .effectiveness import current_day,day_number

COLLECTION='knowledge_effective_v2'


def payload(chunk):
    return dict(chunk_id=chunk['chunk_id'],roles=chunk['roles'],status=chunk['status'],
        valid_from_day=day_number(chunk.get('valid_from','0001-01-01')),
        valid_to_day=day_number(chunk.get('valid_to') or '9999-12-31'))


def _populate_and_check(client, models, name, chunks, vectors, dimensions, *, create=True, verify_params=False, batch_size=128):
    if not client.collection_exists(name):
        if not create:
            raise ValueError('vector collection missing')
        client.create_collection(name, vectors_config=models.VectorParams(size=dimensions, distance=models.Distance.COSINE))
        for start in range(0, len(chunks), batch_size):
            client.upsert(
                name,
                points=[
                    models.PointStruct(
                        id=str(uuid.UUID(c['chunk_id'][:32])),
                        vector=v,
                        payload=payload(c),
                    )
                    for c, v in zip(chunks[start:start + batch_size], vectors[start:start + batch_size], strict=True)
                ],
                wait=True,
            )
    if verify_params:
        parameters = client.get_collection(name).config.params.vectors
        if (
            not isinstance(parameters, models.VectorParams) or parameters.size != dimensions
            or parameters.distance != models.Distance.COSINE
        ):
            raise ValueError('vector collection parameters mismatch')
    _validate_client(client, name, chunks, vectors)


def _validate_client(client, name, chunks, vectors):
    expected = {c['chunk_id']: (c, v) for c, v in zip(chunks, vectors, strict=True)}
    seen = set()
    offset = None
    while True:
        points, offset = client.scroll(name, limit=128, offset=offset, with_payload=True, with_vectors=True)
        for point in points:
            key = (point.payload or {}).get('chunk_id')
            if key not in expected or key in seen or str(point.id) != str(uuid.UUID(key[:32])):
                raise ValueError('vector integrity mismatch')
            chunk, vector = expected[key]
            seen.add(key)
            if point.payload != payload(chunk):
                raise ValueError('vector payload integrity mismatch')
            if not isinstance(point.vector, list) or len(point.vector) != len(vector) or any(
                not math.isfinite(a) or abs(a - b) > 1e-5 for a, b in zip(point.vector, vector, strict=True)
            ):
                raise ValueError('vector values integrity mismatch')
        if offset is None:
            break
    if seen != set(expected):
        raise ValueError('vector count integrity mismatch')


class QdrantVectors:
    available=True
    def __init__(self, chunks, vectors, dimensions, path=None, url=None, *, api_key=None, ca_file=None, collection=COLLECTION, create=True):
        from qdrant_client import QdrantClient, models
        self.models=models
        self.name=collection
        if url:
            self.client = QdrantClient(**qdrant_http_options(url, api_key, ca_file))
        elif path:
            import portalocker
            target = Path(path)
            def _is_uninit(p):
                if p.is_symlink():
                    raise ValueError('vector path must not be a symlink')
                if not p.exists():
                    return True
                return p.is_dir() and not any(p.iterdir())
            just_built = False
            if create and _is_uninit(target):
                target.parent.mkdir(parents=True, exist_ok=True)
                lock_path = target.parent / f'.build-{target.name}.lock'
                if lock_path.is_symlink():
                    raise ValueError('vector build lock path must not be a symlink')
                with portalocker.Lock(str(lock_path), timeout=120):
                    if _is_uninit(target):
                        for stale in target.parent.glob(f'.building-{target.name}-*'):
                            shutil.rmtree(stale, ignore_errors=True)
                        staging = target.parent / f'.building-{target.name}-{uuid.uuid4().hex}'
                        staging_client = None
                        try:
                            staging_client = QdrantClient(path=str(staging), force_disable_check_same_thread=True)
                            _populate_and_check(
                                staging_client, models, self.name, chunks, vectors, dimensions,
                                create=True, batch_size=512,
                            )
                            staging_client.close()
                            staging_client = None
                            if target.is_symlink():
                                raise ValueError('vector path must not be a symlink')
                            if target.exists() and target.is_dir() and not any(target.iterdir()):
                                os.rmdir(target)
                            os.replace(staging, target)
                            just_built = True
                        except Exception:
                            if staging_client is not None:
                                try:
                                    staging_client.close()
                                except Exception:
                                    pass
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
            if target.is_symlink():
                raise ValueError('vector path must not be a symlink')
            self.client = QdrantClient(path=str(target), force_disable_check_same_thread=True)
            if just_built:
                return
            create = False  # Non-empty existing dir with missing collection must fail closed.
        else:
            self.client = QdrantClient(':memory:')
        try:
            _populate_and_check(
                self.client, models, self.name, chunks, vectors, dimensions,
                create=create, verify_params=bool(url or not create),
                batch_size=128 if url else 512,
            )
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
        _validate_client(self.client, self.name, chunks, vectors)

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
