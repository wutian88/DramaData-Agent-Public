import json
from pathlib import Path
import pytest
from agent.auth import Principal


def test_hidden_documents_do_not_change_visible_lexical_statistics(tmp_path):
    from agent.knowledge.ingestion import generate_corpus, canonical, sha
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    root=Path(__file__).resolve().parents[1];corpus=tmp_path/'corpus'
    generate_corpus(root,corpus,variants=1)
    store=IndexStore(tmp_path/'index',root,FakeEmbedding(),corpus);store.build()
    with KnowledgeService(store) as s:first=s._lexical('日活','content',20)
    doc=dict(doc_id='hidden-statistics',version=1,status='current',roles=['admin'],
             metric=None,facts={},text='日活 '*500,source_type='supplemental')
    data=canonical(doc);(corpus/'hidden-statistics.json').write_bytes(data)
    m=json.loads((corpus/'manifest.json').read_bytes());m['files']['hidden-statistics.json']=sha(data)
    (corpus/'manifest.json').write_bytes(canonical(m))
    store.build()
    with KnowledgeService(store) as s:
        assert s._lexical('日活','content',20)==first
        assert s.data['reused_count']>0 and s.data['embedded_count']>0


def test_vector_prefilter_negative_control_refuses_entire_result(tmp_path,monkeypatch):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding());store.build()
    with KnowledgeService(store) as s:
        hidden=next(c for c in s.data['chunks'] if c['metric']=='arppu')
        monkeypatch.setattr(s.vector,'search',lambda *a,**k:[(hidden['chunk_id'],1.0)])
        r=s.retrieve('日活定义',Principal('u','content'),5)
        assert r['status']=='unavailable' and not r['chunks']
        assert r['degraded']==['permission_invariant_failed']


def test_current_source_change_refuses_warm_service(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    from agent.knowledge.ingestion import generate_corpus
    root=Path(__file__).resolve().parents[1];corpus=tmp_path/'corpus'
    generate_corpus(root,corpus,1)
    store=IndexStore(tmp_path/'index',root,FakeEmbedding(),corpus);store.build()
    with KnowledgeService(store) as s:
        p=corpus/'injection.json';p.write_text('corrupt')
        r=s.retrieve('日活定义',Principal('u','admin'),5)
        assert r['status']=='unavailable' and not r['chunks']


def test_api_explanation_has_citations_and_no_sql(tmp_path,monkeypatch):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    from agent.api import create_app
    from fastapi.testclient import TestClient
    import agent.knowledge
    monkeypatch.setenv('ALLOW_DEMO_AUTH','1');monkeypatch.setenv('LLM_MODE','mock')
    store=IndexStore(tmp_path/'index',Path(__file__).resolve().parents[1],FakeEmbedding());store.build()
    with KnowledgeService(store) as s:
        monkeypatch.setattr(agent.knowledge,'retrieve',s.retrieve)
        app=create_app(tmp_path/'warehouse',storage='local');app.state.warehouse.build()
        with TestClient(app) as client:
            r=client.post('/ask',headers={'Authorization':'Bearer demo-admin'},json={'question':'日活怎么算'})
            assert r.status_code==200
            body=r.json();assert body['behavior']=='answer' and body['citations'] and body['sql'] is None
            r=client.post('/ask',headers={'Authorization':'Bearer demo-ads'},json={'question':'arppu怎么算'})
            assert r.status_code==200 and r.json()['behavior']=='refuse'
