"""Public showcase end-to-end offline demonstration test."""
from scripts.public_showcase_demo import run_showcase


def test_public_showcase_demo_end_to_end():
    summary = run_showcase()
    assert summary == {
        "sql_workflow": "answer",
        "rag_lineage": "answer",
        "rbac_refuse": "refuse",
        "compare": "answer",
        "session_403": 403,
        "hitl": {"status": "pending", "owner_only": True},
    }
