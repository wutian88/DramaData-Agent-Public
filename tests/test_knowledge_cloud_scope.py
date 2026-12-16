"""Cloud scope and worker ownership regressions; no API requests."""
from pathlib import Path
import pytest


def test_removed_local_backend_cannot_be_selected():
    from agent.knowledge import embeddings
    assert not hasattr(embeddings, 'LocalQwenEmbedding')
    assert not hasattr(embeddings, '_QwenModel')


def test_integrity_failure_closes_started_validation_worker(tmp_path, monkeypatch):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    import agent.knowledge.service as module
    store = IndexStore(tmp_path, Path(__file__).resolve().parents[1], FakeEmbedding())
    store.build()
    workers = []
    class Worker:
        def __init__(self, *args, **kwargs):
            self.closed = False
            workers.append(self)
        def close(self):
            self.closed = True
    import agent.knowledge.resources as resources
    monkeypatch.setattr(resources, 'BoundedWorker', Worker)
    def corrupt(*args, **kwargs):
        raise ValueError('integrity failure')
    monkeypatch.setattr(module, 'QdrantVectors', corrupt)
    with pytest.raises(ValueError, match='integrity failure'):
        module.KnowledgeService(store)
    assert workers and all(w.closed for w in workers)
