from concurrent.futures import ThreadPoolExecutor
import threading
import pytest
from fastapi.testclient import TestClient
from agent.api import create_app
from warehouse.engine import Warehouse


def test_local_timeout_cancels_and_next_query_still_works(tmp_path):
    w=Warehouse(tmp_path);w.build()
    with pytest.raises(Exception):
        w.query('SELECT SUM(a.amount_cents*b.amount_cents*c.amount_cents*d.amount_cents) AS n FROM dwd_orders a CROSS JOIN dwd_orders b CROSS JOIN dwd_orders c CROSS JOIN dwd_orders d',timeout=0.001)
    assert w.query('SELECT COUNT(*) AS n FROM dwd_users')[0]['n']>0
    with pytest.raises(ValueError,match='byte'):
        w.query('SELECT user_id FROM dwd_users',max_bytes=1)


def test_concurrent_same_session_denied_and_limit_released(tmp_path,monkeypatch):
    import agent.api as module
    w=Warehouse(tmp_path);w.build()
    app=create_app(root=tmp_path,storage='local')
    headers={'Authorization':'Bearer demo-admin'}
    entered=threading.Event();release=threading.Event()
    original=module.ask
    def blocking(*args,**kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args,**kwargs)
    with TestClient(app) as client:
        first=client.post('/ask',headers=headers,json={'question':'付费总额'}).json()
        sid=first['session_id']
        monkeypatch.setattr(module,'ask',blocking)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(client.post,'/ask',headers=headers,json={'question':'付费总额','session_id':sid})
            assert entered.wait(5)
            try:
                assert client.post('/ask',headers=headers,json={'question':'付费总额','session_id':sid}).status_code==409
            finally:release.set()
            assert future.result(timeout=10).status_code==200
        monkeypatch.setattr(module,'ask',original)
        assert client.post('/ask',headers=headers,json={'question':'付费总额','session_id':sid}).status_code==200


def test_api_global_concurrency_cap_and_release(tmp_path,monkeypatch):
    import agent.api as module
    w=Warehouse(tmp_path);w.build()
    app=create_app(root=tmp_path,storage='local')
    headers={'Authorization':'Bearer demo-admin'}
    entered=threading.Barrier(5);release=threading.Event()
    original=module.ask
    def blocking(*args,**kwargs):
        entered.wait(timeout=10)
        assert release.wait(10)
        return original(*args,**kwargs)
    with TestClient(app) as client:
        monkeypatch.setattr(module,'ask',blocking)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures=[pool.submit(client.post,'/ask',headers=headers,json={'question':'付费总额'}) for _ in range(4)]
            entered.wait(timeout=10)
            try:
                assert client.post('/ask',headers=headers,json={'question':'付费总额'}).status_code==429
                import sqlite3
                with sqlite3.connect(tmp_path/'service.sqlite') as db:
                    assert db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]==4
            finally:release.set()
            assert all(f.result(timeout=15).status_code==200 for f in futures)
        monkeypatch.setattr(module,'ask',original)
        assert client.post('/ask',headers=headers,json={'question':'付费总额'}).status_code==200


def test_hdfs_default_capacity_matches_single_jvm_memory_budget(tmp_path,monkeypatch):
    monkeypatch.delenv('MAX_CONCURRENT_QUERIES',raising=False)
    with TestClient(create_app(root=tmp_path,storage='hdfs')) as client:
        assert client.get('/health').json()['max_concurrent_queries']==1


def test_invalid_api_capacity_fails_at_startup(tmp_path,monkeypatch):
    monkeypatch.setenv('MAX_CONCURRENT_QUERIES','0')
    with pytest.raises(ValueError,match='MAX_CONCURRENT_QUERIES'):
        create_app(root=tmp_path,storage='local')
