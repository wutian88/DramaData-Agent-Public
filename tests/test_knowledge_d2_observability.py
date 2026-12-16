from pathlib import Path
import json
from agent.auth import Principal


def test_stopped_validator_has_separate_structured_counter(tmp_path,caplog):
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    root=Path(__file__).resolve().parents[1]
    store=IndexStore(tmp_path,root,FakeEmbedding());store.build()
    with KnowledgeService(store) as service:
        service._validator.close()
        with caplog.at_level('INFO',logger='dramadata.knowledge'):
            for _ in range(2):
                result=service.retrieve('synthetic',Principal('u','admin'))
                assert result['status']=='unavailable'
        logs=[json.loads(r.message) for r in caplog.records if r.name=='dramadata.knowledge']
        assert [r['validation_worker_stopped_requests_total'] for r in logs]==[1,2]


def _idle_worker(pipe):
    pipe.send({'ready':True})
    pipe.recv()


def test_release_audit_detects_a_real_leftover_worker_then_clean_exit():
    from scripts.worker_audit import audit_workers
    from agent.knowledge.resources import BoundedWorker
    worker=BoundedWorker(_idle_worker,(),memory_bytes=256*1024**2)
    pid=worker.process.pid
    try:assert pid in {c['pid'] for c in audit_workers()['children']}
    finally:worker.close()
    assert pid not in {c['pid'] for c in audit_workers()['children']}
