import json
import pytest


def _fixture(tmp_path):
    from agent.knowledge.embeddings import FakeEmbedding
    directory=tmp_path/'index';directory.mkdir()
    chunks=[dict(chunk_id='a'*64,roles=['admin'],status='current')]
    vectors=FakeEmbedding().encode(['dau'])
    (directory/'chunks.json').write_text(json.dumps(chunks))
    (directory/'vectors.json').write_text(json.dumps(vectors))
    return directory,chunks,vectors


def test_prepare_publishes_only_complete_restartable_cache(tmp_path):
    from agent.knowledge.cache import prepare_cache
    from agent.knowledge.vector import QdrantVectors
    directory,chunks,vectors=_fixture(tmp_path)
    target=tmp_path/'cache'
    report=prepare_cache(directory,target,128)
    assert report['published'] and not report['replaced']
    loaded=QdrantVectors(chunks,vectors,128,path=target)
    try:assert loaded.search(vectors[0],'admin',1)[0][0]==chunks[0]['chunk_id']
    finally:loaded.close()


def test_failed_prepare_keeps_original_and_preserves_failure_artifacts(tmp_path,monkeypatch):
    import agent.knowledge.cache as module
    directory,_,_=_fixture(tmp_path)
    target=tmp_path/'cache';target.mkdir();(target/'old').write_text('unchanged')
    def failure(directory,stage,dimensions):
        (stage/'partial').write_text('incomplete')
        raise TimeoutError('injected preparation interruption')
    monkeypatch.setattr(module,'_prepare',failure)
    with pytest.raises(TimeoutError):module.prepare_cache(directory,target,128,recover=True)
    assert (target/'old').read_text()=='unchanged'
    assert list(tmp_path.glob('.cache.preparing-*/partial'))


def test_existing_cache_requires_explicit_recovery_and_is_preserved(tmp_path):
    from agent.knowledge.cache import prepare_cache
    directory,_,_=_fixture(tmp_path)
    target=tmp_path/'cache';target.mkdir();(target/'old').write_text('original')
    with pytest.raises(FileExistsError):prepare_cache(directory,target,128)
    report=prepare_cache(directory,target,128,recover=True)
    from pathlib import Path
    assert report['replaced'] and (Path(report['backup'])/'old').read_text()=='original'


def test_publish_failure_restores_original_cache(tmp_path,monkeypatch):
    import agent.knowledge.cache as module
    directory,_,_=_fixture(tmp_path)
    target=tmp_path/'cache';target.mkdir();(target/'old').write_text('original')
    monkeypatch.setattr(module,'_prepare',lambda *args:None)
    replace=module.os.replace
    def fail_publish(source,dest):
        if '.preparing-' in str(source):raise OSError('injected publication failure')
        return replace(source,dest)
    monkeypatch.setattr(module.os,'replace',fail_publish)
    with pytest.raises(OSError):module.prepare_cache(directory,target,128,recover=True)
    assert (target/'old').read_text()=='original'
