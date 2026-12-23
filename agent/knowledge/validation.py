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


import stat


def _stat_fingerprint(directory, root, corpus, config):
    """Cheap lstat snapshot rejecting symlinks; any mismatch or stat failure falls back to SHA-256."""
    items = []
    directory = Path(directory)
    root = Path(root)
    if directory.is_symlink() or root.is_symlink():
        return None
    for p in (
        directory / 'manifest.json',
        directory / 'chunks.json',
        directory / 'vectors.json',
        directory / 'lexical.sqlite',
        root / 'metrics' / 'm1.yaml',
        root / 'docs' / 'knowledge' / 'approved_rules.json',
    ):
        try:
            st = p.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        items.append((str(p), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    if corpus:
        cdir = Path(corpus)
        try:
            if cdir.is_symlink() or not cdir.is_dir():
                return None
            for entry in sorted(cdir.iterdir()):
                est = entry.lstat()
                if stat.S_ISLNK(est.st_mode):
                    return None
                items.append((str(entry), est.st_dev, est.st_ino, est.st_size, est.st_mtime_ns, est.st_ctime_ns, stat.S_ISREG(est.st_mode)))
        except OSError:
            return None
    return tuple(items)


def source_validation_worker(pipe,root,corpus,embedder_version,config,directory):
    cached_fp = None
    cached_identity = None
    pipe.send({'ready':True})
    while True:
        pipe.recv()
        cur_fp = _stat_fingerprint(directory, root, corpus, config)
        if cached_identity is not None and cur_fp is not None and cur_fp == cached_fp:
            pipe.send({'index_id': cached_identity})
            continue
        meta=validate_index_files(directory,config)
        _,sources=load_sources(root,corpus,max_bytes=config['max_source_bytes'])
        identity=index_identity(sources,embedder_version,config)
        if identity!=meta['index_id']:raise ValueError('source identity mismatch')
        cached_fp = cur_fp
        cached_identity = identity
        pipe.send({'index_id':identity})
