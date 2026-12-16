"""Immutable local index generations and atomic pointer. No data directory scanning."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import uuid

import portalocker
from .ingestion import canonical, sha, load_sources, chunk_document, index_identity
from .embeddings import tokens

DEFAULTS=dict(chunk_size=420, max_chunks=12000, max_source_bytes=64*1024*1024,
              query_timeout_seconds=5, max_query_chars=512, max_k=20,
              min_lexical_overlap=1, dense_min_score=0.5, rrf_constant=60,
              rerank=False, max_index_bytes=256*1024*1024,source_priority='authoritative-first-v1',
              validation_worker_memory_bytes=256*1024**2,
              vector_worker_memory_bytes=512*1024**2,
              build_timeout_seconds=1800,
              effectiveness='live-prefilter-v1',as_of=None)


def atomic_json(path, value):
    path=Path(path)
    temp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with temp.open('wb') as f:
            f.write(canonical(value));f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        temp.unlink(missing_ok=True)


class IndexStore:
    def __init__(self, base, root, embedder, corpus=None, config=None, *, qdrant=None):
        self.base=Path(base).resolve(); self.root=Path(root).resolve()
        self.embedder=embedder;self.corpus=corpus
        self.qdrant = qdrant
        self.config=dict(DEFAULTS,**(config or {}))
        if self.config['rerank']:
            raise ValueError('reranking is not implemented; leave disabled')
        self.base.mkdir(parents=True,exist_ok=True)
        (self.base/'versions').mkdir(exist_ok=True)

    def identity(self):
        docs,sources=load_sources(self.root,self.corpus,max_bytes=self.config['max_source_bytes'])
        return docs,sources,index_identity(sources,self.embedder.version,self.config)

    def build(self):
        import time
        build_deadline=time.monotonic()+self.config['build_timeout_seconds']
        def prepare(directory):
            if self.qdrant is not None:
                self._verify_qdrant(directory, create=True)
            if getattr(self.embedder,'prepared_vectors',False):
                from .derived import prepare_index
                prepare_index(self,directory,deadline=build_deadline)
        expected_pointer = self._read_pointer()
        docs,sources,identity=self.identity()
        final=self.base/'versions'/identity
        if final.exists():
            self._verify(final)
            prepare(final)
            self._activate(identity, expected_pointer)
            return identity
        if sum(len(d['text'].encode()) for d in docs)>self.config['max_source_bytes']:
            raise ValueError('source resource limit exceeded')
        chunks=[]
        for doc in docs:
            for c in chunk_document(doc,self.config['chunk_size']):
                if len(chunks)>=self.config['max_chunks']:raise ValueError('chunk resource limit exceeded')
                from .effectiveness import day_number
                if day_number(c['valid_from'])>day_number(c['valid_to'] or '9999-12-31'):
                    raise ValueError('invalid document effective interval')
                chunks.append(c)
        if len(canonical(chunks))+len(chunks)*self.embedder.dimensions*32>self.config['max_index_bytes']:
            raise ValueError('index resource admission limit exceeded before embedding')
        temp=self.base/'versions'/('.building-'+uuid.uuid4().hex)
        temp.mkdir()
        try:
            old={}
            pointer=self.base/'CURRENT.json'
            if pointer.exists():
                try:
                    prev=self._version(json.loads(pointer.read_bytes())['index_id'])
                    self._verify(prev)
                    old_chunks=json.loads((prev/'chunks.json').read_bytes())
                    old_vectors=json.loads((prev/'vectors.json').read_bytes())
                    old_meta=json.loads((prev/'manifest.json').read_bytes())
                    if old_meta['embedder']==self.embedder.version:
                        old={c['chunk_id']:v for c,v in zip(old_chunks,old_vectors,strict=True)}
                except (OSError,ValueError,KeyError):
                    old={}
            missing=[c for c in chunks if c['chunk_id'] not in old]
            new=self.embedder.encode([c['text'] for c in missing],timeout=(max(.001,build_deadline-time.monotonic()) if getattr(self.embedder,'prepared_vectors',False) else self.config['build_timeout_seconds']))
            if len(new)!=len(missing):
                raise ValueError('embedding result count mismatch')
            old.update({c['chunk_id']:v for c,v in zip(missing,new,strict=True)})
            vectors=[old[c['chunk_id']] for c in chunks]
            for name,value in [('chunks.json',chunks),('vectors.json',vectors)]:
                (temp/name).write_bytes(canonical(value))
            # Separate FTS index per role: BM25 IDF/average length never include hidden chunks.
            conn=sqlite3.connect(temp/'lexical.sqlite')
            try:
                from agent.auth import ROLE_POLICY
                for role in sorted(ROLE_POLICY):
                    conn.execute(f'CREATE VIRTUAL TABLE fts_{role} USING fts5(chunk_id UNINDEXED, source_type UNINDEXED, text, valid_from UNINDEXED, valid_to UNINDEXED)')
                    conn.executemany(f'INSERT INTO fts_{role} VALUES (?,?,?,?,?)',
                        [(c['chunk_id'],c['source_type'],' '.join(tokens(c['text'])),c['valid_from'],c['valid_to']) for c in chunks
                         if role in c['roles'] and c['status']=='current'])
                conn.commit()
            finally:
                conn.close()
            hashes={p.name:sha(p.read_bytes()) for p in temp.iterdir() if p.is_file()}
            meta=dict(index_id=identity,sources=sources,embedder=self.embedder.version,
                      dimensions=self.embedder.dimensions,config=self.config,files=hashes,
                      chunk_count=len(chunks),embedded_count=len(missing),reused_count=len(chunks)-len(missing))
            atomic_json(temp/'manifest.json',meta)
            if sum(p.stat().st_size for p in temp.iterdir())>self.config['max_index_bytes']:
                raise ValueError('index resource limit exceeded')
            os.replace(temp,final)
            prepare(final)
            self._activate(identity, expected_pointer)
            return identity
        finally:
            if temp.exists():
                shutil.rmtree(temp)

    def _version(self, identity):
        import re
        if not isinstance(identity,str) or not re.fullmatch('[0-9a-f]{64}',identity):
            raise ValueError('invalid index identity')
        return self.base/'versions'/identity

    def _verify(self, directory):
        from .validation import validate_index_files
        return validate_index_files(directory,self.config)

    def _verify_qdrant(self, directory, *, create=False):
        from .vector import QdrantVectors, stage2_collection, stage2_qdrant_options

        vectors = QdrantVectors(
            json.loads((directory/'chunks.json').read_bytes()),
            json.loads((directory/'vectors.json').read_bytes()),
            self.embedder.dimensions,
            **stage2_qdrant_options(self.qdrant), collection=stage2_collection(directory.name), create=create,
        )
        vectors.close()

    def _read_pointer(self):
        try:
            return (self.base/'CURRENT.json').read_bytes()
        except FileNotFoundError:
            return None

    def _activate(self, identity, expected_pointer):
        pointer = self.base/'CURRENT.json'
        with portalocker.Lock(str(pointer)+'.lock', timeout=2):
            current = self._read_pointer()
            if current != expected_pointer:
                raise RuntimeError('knowledge index pointer changed during publication')
            previous = json.loads(current)['index_id'] if current is not None else None
            if previous != identity:
                atomic_json(pointer, dict(index_id=identity, previous=previous, generation=uuid.uuid4().hex))

    def open(self):
        pointer=json.loads((self.base/'CURRENT.json').read_bytes())
        directory=self._version(pointer['index_id'])
        meta=self._verify(directory)
        _,_,expected=self.identity()
        if meta['index_id']!=expected:
            raise ValueError('index sources/config identity mismatch; explicit rebuild required')
        return dict(meta,path=directory,chunks=json.loads((directory/'chunks.json').read_bytes()),
                    vectors=json.loads((directory/'vectors.json').read_bytes()))

    def rollback(self, identity):
        expected_pointer = self._read_pointer()
        directory=self._version(identity)
        self._verify(directory)
        if self.qdrant is not None:
            self._verify_qdrant(directory)
        if getattr(self.embedder,'prepared_vectors',False):
            from .derived import validate_prepared_index
            validate_prepared_index(self,directory)
        self._activate(identity, expected_pointer)
