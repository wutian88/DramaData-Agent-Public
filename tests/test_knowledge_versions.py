import json
from pathlib import Path
import pytest


@pytest.mark.parametrize('change', ['embedder', 'chunker', 'policy', 'fixed_date'])
def test_real_identity_changes_still_require_explicit_rebuild(tmp_path, change):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    root = Path(__file__).resolve().parents[1]
    store = IndexStore(tmp_path, root, FakeEmbedding())
    identity = store.build()
    if change == 'embedder':
        store.embedder.version = 'different-fake-model-input-version'
    elif change == 'chunker':
        store.config['chunk_size'] = 240
    elif change == 'policy':
        store.config['source_priority'] = 'changed-policy-version'
    else:
        store.config['as_of'] = '2026-11-18'
    with pytest.raises(ValueError, match='identity'):
        store.open()
    assert json.loads((tmp_path/'CURRENT.json').read_bytes())['index_id'] == identity


def test_atomic_index_reopen_integrity_and_source_fail_closed(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    root = Path(__file__).resolve().parents[1]
    store = IndexStore(tmp_path/'含空格 storage', root, FakeEmbedding())
    first = store.build()
    assert store.build() == first
    assert store.open()['index_id'] == first
    target=store.base/'versions'/first/'chunks.json'
    target.write_text('[]')
    with pytest.raises(ValueError, match='integrity'):
        store.open()


def test_failed_build_cannot_replace_current_and_rollback_is_checked(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    root = Path(__file__).resolve().parents[1]
    store = IndexStore(tmp_path, root, FakeEmbedding())
    one=store.build()
    store.config['chunk_size']=240
    two=store.build()
    assert one!=two and store.open()['index_id']==two
    store.rollback(one)
    with pytest.raises(ValueError, match='sources|identity'):
        store.open()  # Rollback cannot bypass config/source identity.
    store.config['chunk_size']=420
    assert store.open()['index_id']==one
    store.config['max_chunks']=1
    with pytest.raises(ValueError, match='resource'):
        store.build()
    assert json.loads((tmp_path/'CURRENT.json').read_bytes())['index_id']==one



def test_publish_rejects_stale_pointer(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding

    store = IndexStore(tmp_path, Path(__file__).resolve().parents[1], FakeEmbedding())
    first = store.build()
    stale = store._read_pointer()
    store.config['chunk_size'] = 240
    second = store.build()
    with pytest.raises(RuntimeError, match='pointer changed'):
        store._activate(first, stale)
    assert store.open()['index_id'] == second

    store.rollback(first)
    stale = store._read_pointer()
    store.rollback(second)
    store.rollback(first)
    with pytest.raises(RuntimeError, match='pointer changed'):
        store._activate(second, stale)
    assert json.loads(store._read_pointer())['index_id'] == first



def test_replacement_keeps_inflight_service_alive_until_release(tmp_path, monkeypatch):
    from agent.knowledge import backends, service

    pointer = tmp_path / 'indexes-fake' / 'CURRENT.json'
    pointer.parent.mkdir()
    pointer.write_text('{"index_id":"previous"}', encoding='utf-8')

    class Service:
        closed = False

        def __init__(self, *args, **kwargs):
            pass

        def close(self):
            self.closed = True

    monkeypatch.setenv('KNOWLEDGE_STORE', str(tmp_path))
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')
    monkeypatch.setattr(service, 'KnowledgeService', Service)
    monkeypatch.setattr(backends, 'create_store', lambda *args: None)
    monkeypatch.setattr(service, '_configured', None)
    monkeypatch.setattr(service, '_configured_key', None)
    monkeypatch.setattr(service, '_borrowed', {})
    monkeypatch.setattr(service, '_retired', set())

    with service.borrow_configured_service() as in_flight:
        pointer.write_text('{"index_id":"next"}', encoding='utf-8')
        with service.borrow_configured_service() as next_request:
            assert next_request is not in_flight
            assert not in_flight.closed
        assert not in_flight.closed
    assert in_flight.closed
    assert not next_request.closed
