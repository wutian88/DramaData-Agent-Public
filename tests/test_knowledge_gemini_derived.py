import json
import sys
import pytest

def module():
    from agent.knowledge import derived
    return derived

@pytest.fixture
def index(tmp_path):
    from agent.knowledge.ingestion import canonical, sha
    identity='a'*64
    directory=tmp_path/'versions'/identity; directory.mkdir(parents=True)
    chunk=dict(chunk_id='b'*64,roles=['admin'],status='current',valid_from='2026-01-01',valid_to=None)
    for name,data in [('chunks.json',[chunk]),('vectors.json',[[1.0]+[0.0]*767])]:
        (directory/name).write_bytes(canonical(data))
    (directory/'lexical.sqlite').write_bytes(b'fixture')
    files={p.name:sha(p.read_bytes()) for p in directory.iterdir()}
    (directory/'manifest.json').write_bytes(canonical(dict(index_id=identity,embedder='fixture-768',dimensions=768,chunk_count=1,files=files)))
    return directory,tmp_path/'derived'/identity

def test_partial_never_activates(index):
    m=module(); directory,target=index
    with pytest.raises(ValueError):
        m.prepare_generation(directory,target,expected_embedder='wrong')
    assert not target.exists()
    assert not (directory.parent.parent/'CURRENT.json').exists()

def test_missing_query_never_creates(index):
    m=module(); directory,target=index
    with pytest.raises(ValueError,match='preparation'):
        m.open_generation(directory,target,'fixture-768')
    assert not target.exists()

def test_roundtrip_prefilters_and_cache_tamper(index):
    m=module(); directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    adapter=m.open_generation(directory,target,'fixture-768')
    try:
        assert adapter.search([1.0]+[0.0]*767,'admin',1,as_of='2026-11-17')
        assert adapter.search([1.0]+[0.0]*767,'analyst',1,as_of='2026-11-17')==[]
        assert adapter.search([1.0]+[0.0]*767,'admin',1,as_of='2025-01-01')==[]
    finally:adapter.close()
    with (target/'vectors.f32').open('r+b') as f:f.write(b'xxxx')
    with pytest.raises(ValueError):m.open_generation(directory,target,'fixture-768')

def test_canonical_drift(index):
    m=module(); directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    (directory/'vectors.json').write_text('[]')
    with pytest.raises(ValueError):m.open_generation(directory,target,'fixture-768')

def test_partial_collection_rejected(index):
    m=module(); directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    from qdrant_client import QdrantClient
    from agent.knowledge.vector import COLLECTION
    client=QdrantClient(path=str(target/'qdrant'))
    client.delete_collection(COLLECTION);client.close()
    with pytest.raises(ValueError):m.open_generation(directory,target,'fixture-768')

def test_worker_resource_flags():
    m=module()
    assert m.QUERY_START_SECONDS==30
    assert m.WORKER_MEMORY_BYTES==512*1024**2
    assert m.BUILD_MAX_SECONDS==1800

def test_partial_build_never_publishes(index):
    m=module();directory,target=index
    from agent.knowledge.ingestion import canonical,sha
    chunks=json.loads((directory/'chunks.json').read_bytes())
    chunks.append(dict(chunks[0],chunk_id='b'*32+'c'*32)) # Qdrant UUID collision.
    (directory/'chunks.json').write_bytes(canonical(chunks))
    (directory/'vectors.json').write_bytes(canonical([[1.0]+[0.0]*767]*2))
    meta=json.loads((directory/'manifest.json').read_bytes());meta['chunk_count']=2
    for name in meta['files']:meta['files'][name]=sha((directory/name).read_bytes())
    (directory/'manifest.json').write_bytes(canonical(meta))
    with pytest.raises(ValueError):m.prepare_generation(directory,target,expected_embedder='fixture-768')
    assert not target.exists()
    assert list(target.parent.glob('.building-*')) # Diagnosis retained; never activated.

@pytest.mark.parametrize('kind',['id','payload','value'])
def test_point_integrity(index,kind):
    m=module();directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    from qdrant_client import QdrantClient,models
    from agent.knowledge.vector import COLLECTION
    client=QdrantClient(path=str(target/'qdrant'))
    points,_=client.scroll(COLLECTION,with_payload=True,with_vectors=True)
    point=points[0]
    if kind=='id':
        client.delete(COLLECTION,points_selector=models.PointIdsList(points=[point.id]))
        point.id='cccccccc-cccc-cccc-cccc-cccccccccccc'
    elif kind=='payload':point.payload['roles']=['analyst']
    else:point.vector=[0.0,1.0]+[0.0]*766
    client.upsert(COLLECTION,points=[models.PointStruct(id=point.id,payload=point.payload,vector=point.vector)])
    client.close()
    with pytest.raises(ValueError):m.open_generation(directory,target,'fixture-768')

def test_real_bounded_query(index):
    m=module();directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    adapter=m.DerivedBoundedVectors(directory,target,'fixture-768')
    try:
        assert adapter.available
        assert adapter.search([1.0]+[0.0]*767,'admin',1,as_of='2026-11-17')
    finally:adapter.close()

def test_real_bounded_prepare_and_expired_deadline(index):
    m=module();directory,_=index
    from types import SimpleNamespace
    import time
    store=SimpleNamespace(base=directory.parent.parent,embedder=SimpleNamespace(version='fixture-768'))
    with pytest.raises(TimeoutError):m.prepare_index(store,directory,deadline=time.monotonic()-1)
    target=store.base/'derived-qdrant-f32'/directory.name
    assert not target.exists()
    m.prepare_index(store,directory,deadline=time.monotonic()+30)
    assert (target/'manifest.json').is_file()
    adapter=m.DerivedBoundedVectors(directory,target,'fixture-768')
    adapter.close()

def test_wrong_distance_identical_points_rejected(index):
    m=module();directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    from qdrant_client import QdrantClient,models
    from agent.knowledge.vector import COLLECTION
    client=QdrantClient(path=str(target/'qdrant'))
    points,_=client.scroll(COLLECTION,with_payload=True,with_vectors=True)
    client.delete_collection(COLLECTION)
    client.create_collection(COLLECTION,vectors_config=models.VectorParams(size=768,distance=models.Distance.DOT))
    client.upsert(COLLECTION,points=[models.PointStruct(id=p.id,payload=p.payload,vector=p.vector) for p in points])
    client.close()
    # Exercise the independent logical config check past the persistent-file gate.
    manifest=json.loads((target/'manifest.json').read_bytes())
    manifest['qdrant_files']=m.qdrant_hashes(target/'qdrant')
    (target/'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError,match='configuration'):m.open_generation(directory,target,'fixture-768')

def test_proposed_rollback_missing_cache_preserves_current(index, monkeypatch):
    m=module();directory,target=index
    import types
    from agent.knowledge.store import IndexStore, DEFAULTS, atomic_json
    from agent.knowledge.validation import validate_index_files
    directory = directory.resolve()
    base = directory.parent.parent.resolve()
    monkeypatch.setitem(sys.modules, 'agent.knowledge.derived', m)
    pointer = base / 'CURRENT.json'
    atomic_json(pointer, dict(index_id='c'*64, previous=None, generation='active-gen'))
    original_pointer = pointer.read_bytes()
    derived_root = base / 'derived-qdrant-f32'
    derived_target = derived_root / directory.name
    assert not derived_target.exists()
    validated = []
    real_validate = m.validate_prepared_index
    def spy_validate(store_obj, dir_path):
        validated.append(dir_path)
        return real_validate(store_obj, dir_path)
    monkeypatch.setattr(m, 'validate_prepared_index', spy_validate)
    rollback=IndexStore.rollback
    activated=[]
    store=types.SimpleNamespace(
        base=base,
        qdrant=None,
        embedder=types.SimpleNamespace(version='fixture-768',prepared_vectors=True),
        _verify=lambda p:validate_index_files(p,DEFAULTS),
        _version=lambda identity:directory,
        _activate=lambda *args:activated.append(args),
    )
    store._read_pointer = lambda: IndexStore._read_pointer(store)
    with pytest.raises(ValueError, match='knowledge worker integrity or input failure'):
        rollback(store,directory.name)
    assert validated == [directory]
    assert activated==[]
    assert pointer.read_bytes() == original_pointer
    assert not target.exists()
    assert not derived_target.exists()
    assert not derived_root.exists()

def test_sub_tolerance_point_tamper_is_rejected(index):
    m=module();directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    from qdrant_client import QdrantClient,models
    from agent.knowledge.vector import COLLECTION
    client=QdrantClient(path=str(target/'qdrant'))
    points,_=client.scroll(COLLECTION,with_payload=True,with_vectors=True)
    point=points[0];point.vector[1]=1e-6
    client.upsert(COLLECTION,points=[models.PointStruct(id=point.id,payload=point.payload,vector=point.vector)])
    client.close()
    with pytest.raises(ValueError):m.open_generation(directory,target,'fixture-768')

def test_repeated_open_preserves_persistent_hashes(index):
    m=module();directory,target=index
    m.prepare_generation(directory,target,expected_embedder='fixture-768')
    manifest=json.loads((target/'manifest.json').read_bytes())
    assert manifest.get('qdrant_files'), 'persistent collection hashes missing'
    for _ in range(2):
        adapter=m.open_generation(directory,target,'fixture-768');adapter.close()
    assert m.qdrant_hashes(target/'qdrant')==manifest['qdrant_files']
