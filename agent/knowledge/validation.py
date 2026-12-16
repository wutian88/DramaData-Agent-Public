"""Source identity checks run in a killable, memory-bounded process without credentials."""
import hashlib
import json
from pathlib import Path
from .ingestion import load_sources,index_identity


def _hash(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for part in iter(lambda:f.read(1024*1024),b''):h.update(part)
    return h.hexdigest()


def validate_index_files(directory,config):
    directory=Path(directory)
    manifest=directory/'manifest.json'
    if manifest.stat().st_size>1024*1024:raise ValueError('index manifest resource limit')
    meta=json.loads(manifest.read_bytes())
    if set(meta['files'])!={'chunks.json','vectors.json','lexical.sqlite'}:
        raise ValueError('index integrity required files missing')
    total=0
    for name,digest in meta['files'].items():
        path=directory/name
        if path.is_symlink() or path.resolve().parent!=directory or not path.is_file():
            raise ValueError('index integrity path mismatch')
        total+=path.stat().st_size
        if total>config['max_index_bytes']:raise ValueError('index resource limit before read')
        if _hash(path)!=digest:raise ValueError('index integrity mismatch')
    if meta['index_id']!=directory.name:raise ValueError('index integrity identity mismatch')
    return meta


def source_validation_worker(pipe,root,corpus,embedder_version,config,directory):
    pipe.send({'ready':True})
    while True:
        pipe.recv()
        meta=validate_index_files(directory,config)
        _,sources=load_sources(root,corpus,max_bytes=config['max_source_bytes'])
        identity=index_identity(sources,embedder_version,config)
        if identity!=meta['index_id']:raise ValueError('source identity mismatch')
        pipe.send({'index_id':identity})
