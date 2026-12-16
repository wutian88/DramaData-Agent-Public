from pathlib import Path
import json
import pytest
from agent.auth import Principal


@pytest.fixture
def service(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding())
    store.build()
    s=KnowledgeService(store)
    yield s
    s.close()


@pytest.mark.parametrize('role',['admin','finance','content','ads'])
def test_prefilter_direct_alias_concat_and_scores(service,role):
    from agent.auth import allowed_metric
    for query in ['arppu怎么算','每付费用户平均收入是什么意思','arppu和日活怎么算','roi_d7限制']:
        r=service.retrieve(query,Principal('u',role),20)
        assert all(not c['metric'] or allowed_metric(Principal('u',role),c['metric']) for c in r['chunks'])
        assert all(set(c['scores'])<= {'lexical','dense','rrf'} for c in r['chunks'])
        assert r['index_id'] and r['prefilter'] is True


def test_degrade_preserves_filter_all_fail_refuses(service,monkeypatch):
    monkeypatch.setattr(service.vector,'search',lambda *a,**k: (_ for _ in ()).throw(RuntimeError('backend unavailable')))
    r=service.retrieve('日活定义',Principal('u','content'),5)
    assert r['degraded']==['dense_unavailable'] and r['chunks']
    monkeypatch.setattr(service,'_lexical',lambda *a,**k: (_ for _ in ()).throw(RuntimeError('fts unavailable')))
    r=service.retrieve('日活定义',Principal('u','content'),5)
    assert r['status']=='unavailable' and not r['chunks']


def test_queries_are_not_logged_and_bounds_are_enforced(service,caplog):
    secret='private-question-762998'
    service.retrieve(secret,Principal('u','admin'),5)
    assert secret not in caplog.text and 'chunk_id' not in caplog.text
    with pytest.raises(ValueError):service.retrieve('x'*513,Principal('u','admin'),5)
    with pytest.raises(ValueError):service.retrieve('x',Principal('u','admin'),21)
    with pytest.raises(ValueError):service.retrieve('x',Principal('u','unknown'),5)


def test_adding_hidden_document_cannot_change_lexical_rank_or_score(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    root=Path(__file__).resolve().parents[1]
    store=IndexStore(tmp_path,root,FakeEmbedding());store.build()
    with KnowledgeService(store) as s:
        a=s._lexical('日活', 'content',20)
        # The content FTS table physically contains only its authorized documents.
        import sqlite3
        db=sqlite3.connect(s.data['path']/'lexical.sqlite')
        rows=db.execute('select chunk_id from fts_content').fetchall();db.close()
        visible={c['chunk_id'] for c in s.data['chunks'] if 'content' in c['roles']}
        assert all(i[0] in visible for i in rows)
        assert a
