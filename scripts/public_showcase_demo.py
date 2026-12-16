"""Self-contained offline showcase covering RBAC, RAG, Text-to-SQL, /compare, 403 session downgrade, and HITL."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory


def run_showcase() -> dict:
    from fastapi.testclient import TestClient

    from agent.api import create_app
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    from agent.knowledge.store import IndexStore
    import agent.knowledge.service as ks_mod
    from warehouse.engine import Warehouse

    repo_root = Path(__file__).resolve().parents[1]
    env_backup = {
        k: os.environ.get(k)
        for k in ("ALLOW_DEMO_AUTH", "LLM_MODE", "AGENT_PAIR_API", "KNOWLEDGE_EMBEDDING", "STAGE2_APP_DSN", "DRAMA_AUTH_CONFIG")
    }
    os.environ["ALLOW_DEMO_AUTH"] = "1"
    os.environ["LLM_MODE"] = "mock"
    os.environ["AGENT_PAIR_API"] = "1"
    os.environ["KNOWLEDGE_EMBEDDING"] = "fake"
    os.environ.pop("STAGE2_APP_DSN", None)
    os.environ.pop("DRAMA_AUTH_CONFIG", None)

    with TemporaryDirectory(prefix="dramadata-showcase-") as tmp_str:
        tmp = Path(tmp_str)
        wh = Warehouse(tmp / "wh")
        wh.build(profile="smoke")
        store = IndexStore(tmp / "kstore", repo_root, FakeEmbedding())
        store.build()
        ksvc = KnowledgeService(store)

        @contextmanager
        def _borrow():
            yield ksvc

        orig_borrow = ks_mod.borrow_configured_service
        ks_mod.borrow_configured_service = _borrow
        try:
            app = create_app(
                root=tmp / "app",
                warehouse=wh,
                routing_enabled=True,
                knowledge_retriever=ksvc.retrieve,
                pair_runtime=(ksvc, None),
            )
            h_content = {"Authorization": "Bearer demo-content"}
            h_finance = {"Authorization": "Bearer demo-finance"}
            summary: dict = {}

            with TestClient(app) as client:
                # 1. Text-to-SQL / workflow answer (authorized)
                sql_res = client.post("/ask", headers=h_content, json={"question": "2026-01-01 到 2026-01-03 日活是多少"})
                assert sql_res.status_code == 200 and sql_res.json()["behavior"] == "answer"
                summary["sql_workflow"] = sql_res.json()["behavior"]

                # 2. RAG knowledge answer + lineage (authorized)
                rag_res = client.post("/ask", headers=h_content, json={"question": "日活怎么算？它的来源表是什么？"})
                assert rag_res.status_code == 200 and rag_res.json()["behavior"] == "answer"
                summary["rag_lineage"] = rag_res.json()["behavior"]

                # 3. RBAC refusal (content asks finance-only metric)
                rbac_res = client.post("/ask", headers=h_content, json={"question": "净付费收入怎么算？"})
                assert rbac_res.status_code == 200 and rbac_res.json()["behavior"] == "refuse"
                summary["rbac_refuse"] = rbac_res.json()["behavior"]

                # 4. Dual-metric /compare
                cmp_res = client.post("/compare", headers=h_content, json={"question": "2026-01-01 至 2026-01-03 日活和新增用户按天展示"})
                assert cmp_res.status_code == 200 and cmp_res.json()["behavior"] == "answer"
                summary["compare"] = cmp_res.json()["behavior"]

                # 5. Cross-owner session reuse fail-closed 403
                fin_res = client.post("/ask", headers=h_finance, json={"question": "净付费收入怎么算？"})
                assert fin_res.status_code == 200
                sid = fin_res.json()["session_id"]
                hijack = client.post("/ask", headers=h_content, json={"question": "再按天拆一下", "session_id": sid})
                assert hijack.status_code == 403 and hijack.json()["error_code"] == "SESSION_CONTEXT_FORBIDDEN"
                summary["session_403"] = hijack.status_code

                # 6. HITL handoff + /hitl/{case_id}
                hitl_res = client.post("/ask", headers=h_content, json={"question": "转人工复核"})
                assert hitl_res.status_code == 200 and hitl_res.json()["behavior"] == "hitl"
                cid = hitl_res.json()["case_id"]
                assert client.get(f"/hitl/{cid}", headers=h_content).status_code == 200
                assert client.get(f"/hitl/{cid}", headers=h_finance).status_code == 403
                summary["hitl"] = {"status": hitl_res.json()["status"], "owner_only": True}

            return summary
        finally:
            ksvc.close()
            ks_mod.borrow_configured_service = orig_borrow
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    print(json.dumps(run_showcase(), ensure_ascii=False, indent=2))
