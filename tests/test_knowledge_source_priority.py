from pathlib import Path


def test_authoritative_explanation_not_displaced_by_near_duplicate_flood(tmp_path):
    from agent.knowledge.ingestion import generate_corpus
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    from agent.knowledge.evaluation import evaluate,assert_gate
    root=Path(__file__).resolve().parents[1]
    generate_corpus(root,tmp_path/'corpus',variants=3)
    store=IndexStore(tmp_path/'index',root,FakeEmbedding(),tmp_path/'corpus');store.build()
    with KnowledgeService(store) as service:
        assert_gate(evaluate(service))
