"""Synthetic read concurrency and effective-date boundaries."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from agent.auth import Principal


def test_parallel_readers_keep_role_prefilter_and_close_fails_closed(tmp_path):
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.store import IndexStore
    from agent.knowledge.service import KnowledgeService
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding())
    store.build()
    service=KnowledgeService(store)
    roles=['content','ads','admin','finance']*3
    def read(role):
        result=service.retrieve('ctr口径定义',Principal('synthetic',role),5)
        assert result['status']=='ok'
        assert all(role in chunk['roles'] for chunk in result['chunks'])
        if role in ('content','ads'):
            assert all(chunk['metric']!='ctr' for chunk in result['chunks'])
        return result['index_id']
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            ids=list(executor.map(read,roles))
        assert len(set(ids))==1
    finally:
        service.close()
    assert service.retrieve('日活定义',Principal('synthetic','admin'),5)['status']=='unavailable'


def test_effective_intervals_are_preserved_for_live_prefilter(tmp_path,monkeypatch):
    from agent.knowledge.embeddings import FakeEmbedding
    import agent.knowledge.store as module
    def doc(name,start,end):
        return dict(doc_id=name,path=name+'.json',text='synthetic rule',roles=['admin'],
                    status='current',facts={},valid_from=start,valid_to=end)
    docs=[doc('future','2027-01-01',None),doc('expired','2026-01-01','2026-11-16'),
          doc('boundary','2026-11-17','2026-11-17')]
    monkeypatch.setattr(module,'load_sources',lambda *a,**k:(docs,{'synthetic':'hash'}))
    store=module.IndexStore(tmp_path,tmp_path,FakeEmbedding(),config={'as_of':'2026-11-17'})
    store.build()
    indexed={chunk['doc_id']:chunk for chunk in store.open()['chunks']}
    assert all(c['status']=='current' for c in indexed.values())
    assert indexed['future']['valid_from']=='2027-01-01'
    assert indexed['expired']['valid_to']=='2026-11-16'
    assert indexed['boundary']['valid_from']==indexed['boundary']['valid_to']=='2026-11-17'


def test_close_overlaps_an_active_reader_without_closing_vector_under_it(tmp_path):
    import threading
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.store import IndexStore
    from agent.knowledge.service import KnowledgeService
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding())
    store.build()
    entered=threading.Event();release=threading.Event();closing=threading.Event()
    class ControlledVector:
        available=True
        closed=False
        def search(self,*args,**kwargs):
            entered.set()
            assert release.wait(2)
            assert not self.closed
            return []
        def close(self):self.closed=True
    vector=ControlledVector()
    service=KnowledgeService(store,vector=vector)
    result=[]
    reader=threading.Thread(target=lambda:result.append(service.retrieve('日活定义',Principal('u','content'))))
    def close():
        closing.set()
        service.close()
    closer=threading.Thread(target=close)
    try:
        reader.start()
        assert entered.wait(2)
        closer.start()
        assert closing.wait(1)
        closer.join(.05)
        assert closer.is_alive() and not vector.closed
    finally:
        release.set();reader.join(3)
        if closer.ident is not None:closer.join(3)
        service.close()
    assert not reader.is_alive() and not closer.is_alive()
    assert vector.closed and result and result[0]['status']=='ok'
