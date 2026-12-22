from contextlib import contextmanager
import json

from fastapi.testclient import TestClient
import pytest

from agent import observability as obs
from agent.api import create_app
from agent.auth import Principal
from agent.engine import ask
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.service import KnowledgeService
from agent.knowledge.store import IndexStore
from simulator.generate import generate_raw
from warehouse.engine import Warehouse

ADMIN = Principal(user_id='u-admin', role='admin')
CONTENT = Principal(user_id='u-content', role='content')


def test_normal_and_true_zero_with_sanitized_metrics(tmp_path, monkeypatch):
    events = []
    registry = obs.MetricsRegistry()
    monkeypatch.setattr(obs, 'REGISTRY', registry)
    monkeypatch.setattr(obs, 'log_event', lambda event, **kw: events.append((event, kw)))

    wh = Warehouse(tmp_path, storage='local')
    wh.build(profile='smoke', batch_id='b-normal')

    token = obs.bind_request_id(obs.new_request_id())
    try:
        res_pay = ask('付费总额', ADMIN, wh, mode='mock')
        assert res_pay['behavior'] == 'answer'
        assert res_pay['rows'] == [{'value': 1050.0}]

        res_zero = ask('昨天新用户数', ADMIN, wh, mode='mock')
        assert res_zero['behavior'] == 'answer'
        assert res_zero['rows'] == [{'value': 0}]
        assert res_zero.get('data_check') == 'true_zero'

        prom_text = registry.render()
        assert 'dramadata_data_checks_total{pipeline="single_mock",status="ok"}' in prom_text
        data_events = [kw for ev, kw in events if ev == 'ask.data_check']
        assert len(data_events) == 2
        assert '2026-01-14' not in prom_text
    finally:
        obs.reset_request_id(token)


def test_delayed_table_and_missing_partition_and_recovery(tmp_path):
    wh = Warehouse(tmp_path, storage='local')
    wh.build(profile='smoke', batch_id='b-init')
    ver = wh.status()['version']

    # 1. Delayed table: dwd_orders only published up to 2026-01-12 while data_as_of=2026-01-14
    with wh._connect_registry() as con:
        con.execute(
            "DELETE FROM publish_registry WHERE version=? AND table_name='dwd_orders' AND dt > '2026-01-12'",
            (ver,),
        )
    res_delayed = ask('付费总额', ADMIN, wh, mode='mock')
    assert res_delayed['behavior'] == 'clarify'
    assert res_delayed['error_category'] == 'delayed'
    assert res_delayed['rows'] == []
    assert '2026-01-12' in res_delayed['answer']

    # 2. Missing partition on dwd_activity (2026-01-10)
    with wh._connect_registry() as con:
        con.execute(
            "DELETE FROM publish_registry WHERE version=? AND table_name='dwd_activity' AND dt = '2026-01-10'",
            (ver,),
        )
    res_missing = ask('2026-01-08至2026-01-14日活跃用户', ADMIN, wh, mode='mock')
    assert res_missing['behavior'] == 'clarify'
    assert res_missing['error_category'] == 'missing_partition'
    assert res_missing['rows'] == []
    assert '缺失分区' in res_missing['answer']

    # Follow-up inheriting window & metric still catches missing_partition without silent date rewrite
    res_followup_dau = ask('那按渠道呢', ADMIN, wh, session=res_missing['plan'], mode='mock')
    assert res_followup_dau['behavior'] == 'clarify'
    assert res_followup_dau['error_category'] == 'missing_partition'
    assert res_followup_dau['rows'] == []

    # 2. Recovery: publish a fresh healthy batch
    wh.build(profile='smoke', batch_id='b-recovered')
    res_rec = ask('2026-01-08至2026-01-14日活跃用户', ADMIN, wh, mode='mock')
    assert res_rec['behavior'] == 'answer'
    assert len(res_rec['rows']) == 1


def test_quality_failed_and_permission_first(tmp_path):
    wh = Warehouse(tmp_path, storage='local')
    wh.build(profile='smoke', batch_id='b-1')
    ver = wh.status()['version']

    with wh._connect_registry() as con:
        con.execute("UPDATE quality_results SET passed=0 WHERE version=? AND rule='order_key'", (ver,))

    # Restricted role MUST be refused by RBAC BEFORE any quality check leaks warehouse state
    res_unauth = ask('付费总额', CONTENT, wh, mode='mock')
    assert res_unauth['behavior'] == 'refuse'
    assert res_unauth.get('error_category') == 'metric_not_authorized'

    # Authorized role gets explicit quality_failed error
    res_admin = ask('付费总额', ADMIN, wh, mode='mock')
    assert res_admin['behavior'] == 'error'
    assert res_admin.get('error_category') == 'quality_failed'
    assert res_admin['rows'] == []


def test_duplicate_and_null_keys_emit_warnings_without_blocking(tmp_path):
    raw = generate_raw(profile='smoke')
    # Inject a duplicate order and a null-key order
    dup_order = dict(raw['fact_order'][0])
    null_order = dict(raw['fact_order'][0], order_id=None)
    raw['fact_order'].extend([dup_order, null_order])

    wh = Warehouse(tmp_path, storage='local')
    report = wh.build(raw=raw, batch_id='b-warn')
    warn_rules = {w['rule'] for w in report['quality']['warnings']}
    assert 'duplicate_key_detected' in warn_rules
    assert 'key_null_detected' in warn_rules

    res = ask('付费总额', ADMIN, wh, mode='mock')
    assert res['behavior'] == 'answer'
    assert res['rows'] == [{'value': 1050.0}]
    assert any(w['rule'] == 'duplicate_key_detected' for w in res.get('data_quality_warnings', []))
    assert '数据质量提示' in res['answer']


def test_pair_route_blocks_missing_partition_and_delayed(tmp_path, monkeypatch):
    monkeypatch.setenv('ALLOW_DEMO_AUTH', '1')
    monkeypatch.setenv('AGENT_PAIR_API', '1')
    monkeypatch.setenv('LLM_MODE', 'mock')
    monkeypatch.setenv('KNOWLEDGE_EMBEDDING', 'fake')

    wh = Warehouse(tmp_path, storage='local')
    wh.build(profile='smoke', batch_id='b-pair')
    ver = wh.status()['version']
    from pathlib import Path
    store = IndexStore(tmp_path / 'kstore', Path(__file__).resolve().parents[1], FakeEmbedding())
    store.build()
    svc = KnowledgeService(store)

    app = create_app(tmp_path, storage='local', warehouse=wh, knowledge_retriever=svc, pair_runtime=(svc, None))
    try:
        with TestClient(app) as client:
            # Missing partition on dwd_activity -> 422
            with wh._connect_registry() as con:
                con.execute(
                    "DELETE FROM publish_registry WHERE version=? AND table_name='dwd_activity' AND dt='2026-01-10'",
                    (ver,),
                )
            resp = client.post(
                '/compare',
                headers={'Authorization': 'Bearer demo-admin'},
                json={'question': '对比最近7天日活跃用户和新增用户'},
            )
            assert resp.status_code == 422
            assert '缺失分区' in resp.json()['detail']
    finally:
        svc.close()


def test_leading_partition_missing_and_metadata_missing_and_unverified_fail_closed(tmp_path):
    wh = Warehouse(tmp_path, storage='local')
    wh.build(profile='smoke', batch_id='b-edge')
    ver = wh.status()['version']

    # 1. Leading partition of queried window missing (2026-01-01..2026-01-02) while batch_min_dt=2026-01-01
    with wh._connect_registry() as con:
        con.execute(
            "DELETE FROM publish_registry WHERE version=? AND table_name='dwd_activity' AND dt IN ('2026-01-01', '2026-01-02')",
            (ver,),
        )
    res_leading = ask('2026-01-01至2026-01-07日活跃用户', ADMIN, wh, mode='mock')
    assert res_leading['behavior'] == 'clarify'
    assert res_leading['error_category'] == 'missing_partition'
    assert res_leading['rows'] == []

    # 2. Historical pre-batch date (2025-01-01) is NOT mislabeled as true_zero
    res_hist = ask('2025-01-01至2025-01-07付费总额', ADMIN, wh, mode='mock')
    assert res_hist.get('data_check') != 'true_zero'

    # 3. Whole table publish_registry missing while partition_stats still present -> quality_failed
    with wh._connect_registry() as con:
        con.execute("DELETE FROM publish_registry WHERE version=? AND table_name='dwd_orders'", (ver,))
    res_no_reg = ask('付费总额', ADMIN, wh, mode='mock')
    assert res_no_reg['behavior'] == 'error'
    assert res_no_reg['error_category'] == 'quality_failed'

    # 4. Both publish_registry and partition_stats missing -> quality_failed
    with wh._connect_registry() as con:
        con.execute("DELETE FROM publish_registry WHERE version=?", (ver,))
        con.execute("DELETE FROM partition_stats WHERE version=?", (ver,))
    res_no_meta = ask('付费总额', ADMIN, wh, mode='mock')
    assert res_no_meta['behavior'] == 'error'
    assert res_no_meta['error_category'] == 'quality_failed'

    # 5. Unverified snapshot without inspect_freshness_and_quality fails closed
    class _UnverifiedWh:
        storage = 'local'
        def status(self):
            return {'data_as_of': '2026-01-14', 'batch_id': 'b-fake', 'version': 'v-fake'}
        def current_batch(self):
            return 'b-fake'
        def query(self, *a, **k):
            return [{'value': 999}]

    res_unverified = ask('付费总额', ADMIN, _UnverifiedWh(), mode='mock')
    assert res_unverified['behavior'] == 'error'
    assert res_unverified['error_category'] == 'quality_failed'
    assert res_unverified['rows'] == []

    # 6. Newer failed build after published snapshot emits latest_build_failed warning without blocking active data
    wh_warn = Warehouse(tmp_path / 'wh_warn', storage='local')
    wh_warn.build(profile='smoke', batch_id='b-good')
    with pytest.raises(ValueError, match='quality gate failed'):
        wh_warn.build(profile='smoke', batch_id='b-bad', fail_quality=True)
    res_warn = ask('付费总额', ADMIN, wh_warn, mode='mock')
    assert res_warn['behavior'] == 'answer'
    assert any(w['rule'] == 'latest_build_failed' for w in res_warn.get('data_quality_warnings', []))
