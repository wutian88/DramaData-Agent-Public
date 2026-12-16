"""Task D synthetic-only ingestion contracts; never open evaluation datasets."""
import importlib.util
import json
from pathlib import Path
import pytest


def test_knowledge_ingestion_exists():
    assert importlib.util.find_spec('agent.knowledge') is not None, 'Task D ingestion not implemented'


def test_deterministic_chunks_have_offsets_and_size_bounds():
    from agent.knowledge.ingestion import chunk_document
    doc = dict(doc_id='sample', path='synthetic/sample.json', text='章节一\n\n'+'汉字Mixed '*600,
               roles=['admin'], status='current', facts={})
    a = chunk_document(doc, 240)
    assert a == chunk_document(doc, 240)
    assert len(a) > 1 and all(0 < len(c['text']) <= 240 for c in a)
    assert len({c['chunk_id'] for c in a}) == len(a)
    for c in a:
        assert doc['text'][c['start']:c['end']] == c['text']
    assert chunk_document(dict(doc, text=''), 240) == []


def test_corpus_generation_is_repeatable_and_catalog_derived(tmp_path):
    from agent.knowledge.ingestion import generate_corpus, load_sources
    root = Path(__file__).resolve().parents[1]
    a, b = tmp_path/'a', tmp_path/'b'
    ma = generate_corpus(root, a, variants=2)
    mb = generate_corpus(root, b, variants=2)
    assert ma == mb
    docs, sources = load_sources(root, a)
    assert len(docs) >= 38 and 'metrics/m1.yaml' in sources
    assert not any('eval/' in p or '.env' in p for p in sources)
    p1 = [d for d in docs if d.get('metric') == 'arppu']
    assert p1 and all(d['roles'] == ['admin', 'finance'] for d in p1)


def test_unlisted_or_modified_corpus_rejected(tmp_path):
    from agent.knowledge.ingestion import generate_corpus, load_sources
    root = Path(__file__).resolve().parents[1]
    generate_corpus(root, tmp_path, variants=1)
    path = next(tmp_path.glob('*.json'))
    if path.name == 'manifest.json':
        path = next(p for p in tmp_path.glob('*.json') if p.name != 'manifest.json')
    path.write_text('{}')
    with pytest.raises(ValueError, match='hash|manifest'):
        load_sources(root, tmp_path)


def test_version_identity_binds_sources_embedding_chunker_and_config():
    from agent.knowledge.ingestion import index_identity
    a = index_identity({'a':'123'}, 'fake-v1', {'chunk_size':240})
    assert a == index_identity({'a':'123'}, 'fake-v1', {'chunk_size':240})
    assert len({a, index_identity({'a':'456'}, 'fake-v1', {'chunk_size':240}),
                index_identity({'a':'123'}, 'fake-v2', {'chunk_size':240}),
                index_identity({'a':'123'}, 'fake-v1', {'chunk_size':241})}) == 4
