from pathlib import Path
import pytest


def test_synthetic_dev_gate_and_negative_controls(tmp_path):
    from agent.knowledge.evaluation import evaluate,assert_gate
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.store import IndexStore
    from agent.knowledge.service import KnowledgeService
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding());store.build()
    with KnowledgeService(store) as service:
        report=evaluate(service)
        assert report['positive_cases']>=30 and report['negative_cases']>=8
        assert_gate(report)
        for field in ['hit_at_5','mrr','citation_correctness','out_of_scope_refusal']:
            broken=dict(report,**{field:0})
            with pytest.raises(AssertionError):assert_gate(broken)


def test_fully_broken_index_cannot_pass_engineering_gate(tmp_path,monkeypatch):
    from agent.knowledge.evaluation import evaluate,assert_gate
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.store import IndexStore
    from agent.knowledge.service import KnowledgeService
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding());store.build()
    with KnowledgeService(store) as service:
        monkeypatch.setattr(service,'retrieve',lambda *a,**k:dict(status='unavailable',chunks=[],index_id='broken',degraded=[],elapsed_ms=0))
        with pytest.raises(AssertionError):assert_gate(evaluate(service))


def test_destroyed_relevance_threshold_is_detected(tmp_path):
    from agent.knowledge.evaluation import evaluate,assert_gate
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.store import IndexStore
    from agent.knowledge.service import KnowledgeService
    store=IndexStore(tmp_path,Path(__file__).resolve().parents[1],FakeEmbedding(),
                     config={'min_lexical_overlap':999,'dense_min_score':1.1})
    store.build()
    with KnowledgeService(store) as s:
        with pytest.raises(AssertionError):assert_gate(evaluate(s))
