"""Explicit offline preparation of disposable vector caches. Never calls an embedder.

Run with readers stopped. Failed builds remain for inspection; original caches are
never deleted. This is a directory rename protocol, not a crash-atomic pointer.
"""
import argparse
import json
import os
from pathlib import Path
import uuid
import portalocker

from .resources import BoundedWorker
from .vector import QdrantVectors


def _prepare_worker(pipe,directory,stage,dimensions):
    directory=Path(directory)
    chunks=json.loads((directory/'chunks.json').read_bytes())
    vectors=json.loads((directory/'vectors.json').read_bytes())
    vector=QdrantVectors(chunks,vectors,dimensions,path=stage)
    vector.close()
    # Validate all persisted payloads and values after closing and reopening.
    vector=QdrantVectors(chunks,vectors,dimensions,path=stage)
    vector.close()
    pipe.send({'ready':True})


def _prepare(directory,stage,dimensions):
    # Separate offline maintenance allowance. Live startup remains 30s, query 5s,
    # and address-space/commit limit remains 512 MiB. No automatic retry.
    with BoundedWorker(_prepare_worker,(str(directory),str(stage),dimensions),
                       memory_bytes=512*1024**2,start_timeout=120):
        pass


def prepare_cache(directory,target,dimensions,*,recover=False):
    directory=Path(directory).resolve();target=Path(target).resolve()
    if not isinstance(dimensions,int) or isinstance(dimensions,bool) or not 1<=dimensions<=4096:
        raise ValueError('invalid vector dimensions')
    if target==directory or directory in target.parents or target in directory.parents:
        raise ValueError('source index and derived cache must be separate')
    target.parent.mkdir(parents=True,exist_ok=True)
    with portalocker.Lock(str(target)+'.prepare.lock',timeout=1):
        if target.exists() and not recover:
            raise FileExistsError('cache exists; explicit offline recovery required')
        token=uuid.uuid4().hex
        stage=target.with_name('.'+target.name+'.preparing-'+token)
        stage.mkdir()
        _prepare(directory,stage,dimensions)
        backup=None
        if target.exists():
            backup=target.with_name('.'+target.name+'.backup-'+token)
            os.replace(target,backup)
        try:
            os.replace(stage,target)
        except BaseException:
            if backup is not None:os.replace(backup,target)
            raise
        return dict(published=True,replaced=backup is not None,
                    backup=str(backup) if backup else None,target=str(target),
                    offline_timeout_seconds=120,memory_bytes=512*1024**2)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory',required=True)
    parser.add_argument('--target',required=True)
    parser.add_argument('--dimensions',type=int,required=True)
    parser.add_argument('--recover',action='store_true',help='readers must be stopped; preserve old cache in backup')
    args=parser.parse_args()
    print(json.dumps(prepare_cache(args.directory,args.target,args.dimensions,recover=args.recover)))


if __name__=='__main__':main()
