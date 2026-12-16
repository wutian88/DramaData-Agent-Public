from pathlib import Path
import pytest
from agent.auth import Principal


@pytest.mark.parametrize('q',['本月日活怎么算','过去7天日活口径','6月1日至6月7日日活怎么算'])
def test_date_explanation_ambiguity_keeps_legacy_route(q):
    from agent.planner import knowledge_intent
    assert not knowledge_intent(q)


def test_cold_vector_unavailable_still_has_authorized_lexical_results(tmp_path,monkeypatch):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    import agent.knowledge.service as module
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding());store.build()
    monkeypatch.setattr(module,'QdrantVectors',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('vector down')))
    with module.KnowledgeService(store) as s:
        r=s.retrieve('日活定义',Principal('u','content'),5)
        assert r['status']=='ok' and r['chunks'] and 'dense_unavailable' in r['degraded']


def test_general_rules_and_metric_specific_null_explanations(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    from agent.knowledge.answer import explain
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding());store.build()
    with KnowledgeService(store) as s:
        r=explain('知识模块有什么限制',Principal('u','content'),retriever=s.retrieve)
        assert r['behavior']=='answer' and r['citations']
        r=explain('为什么日活是NULL',Principal('u','admin'),retriever=s.retrieve)
        assert '未成熟的 cohort' not in r['answer']
        r=explain('为什么ctr是NULL',Principal('u','admin'),retriever=s.retrieve)
        assert '分母为0' in r['answer']


def test_citation_is_verified_against_real_source_not_only_index(tmp_path):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.evaluation import validate_source_citation
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding());store.build()
    c=next(c for c in store.open()['chunks'] if c['metric']=='dau')
    assert validate_source_citation(store.root,None,c)
    c=dict(c,source_locator=dict(c['source_locator'],start_line=99999))
    assert not validate_source_citation(store.root,None,c)



@pytest.mark.parametrize(
    ('fault', 'status', 'degraded', 'vector_calls'),
    [
        ('lexical', 'unavailable', 'lexical_unavailable', 0),
        ('vector', 'unavailable', 'dense_unavailable', 1),
        ('timeout', 'ok', 'dense_timeout', 1),
        ('timeout_without_evidence', 'unavailable', 'dense_timeout', 1),
    ],
)
def test_stage2_knowledge_failure_policy(tmp_path, monkeypatch, fault, status, degraded, vector_calls):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService

    class FaultingVector:
        calls = 0

        def search(self, *args, **kwargs):
            self.calls += 1
            if fault.startswith('timeout'):
                raise TimeoutError('vector budget exhausted')
            raise RuntimeError('vector unavailable')

        def close(self):
            pass

    store = IndexStore(tmp_path, Path(__file__).resolve().parents[1], FakeEmbedding())
    store.build()
    vector = FaultingVector()
    with KnowledgeService(store, vector=vector, stage2_policy=True) as service:
        if fault == 'lexical':
            def fail_lexical(*args, **kwargs):
                raise RuntimeError('FTS unavailable')
            monkeypatch.setattr(service, '_lexical', fail_lexical)
        elif fault == 'timeout_without_evidence':
            monkeypatch.setattr(service, '_lexical', lambda *args, **kwargs: [])
        result = service.retrieve('日活定义', Principal('u', 'content'))
    assert result['status'] == status
    assert result['degraded'] == [degraded]
    assert bool(result['chunks']) is (status == 'ok')
    assert vector.calls == vector_calls
