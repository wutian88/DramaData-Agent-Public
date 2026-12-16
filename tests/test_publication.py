import pytest
from warehouse.engine import Warehouse
from simulator.generate import generate_raw


def test_failed_quality_keeps_actual_query_on_old_snapshot(tmp_path):
    w = Warehouse(tmp_path)
    raw = generate_raw()
    w.build(raw=raw, batch_id="good")
    before = w.query("SELECT SUM(amount_cents) AS n FROM dwd_orders")
    raw["fact_order"][0]["amount_cents"] += 10000
    with pytest.raises(ValueError, match="quality"):
        w.build(raw=raw, batch_id="bad", fail_quality=True)
    assert Warehouse(tmp_path).current_batch() == "good"
    assert Warehouse(tmp_path).query("SELECT SUM(amount_cents) AS n FROM dwd_orders") == before
    assert len(list((tmp_path/"snapshots").glob("*.duckdb"))) >= 2


def test_published_catalog_has_no_raw_staging_or_registry(tmp_path):
    w = Warehouse(tmp_path); w.build()
    names = {r["table_name"] for r in w.query("SELECT table_name FROM information_schema.tables")}
    assert "dwd_users" in names
    assert not any(n.startswith("ods_") for n in names)
    with pytest.raises(Exception):
        w.query("SELECT * FROM publish_registry")


def test_pinned_request_finishes_against_one_version(tmp_path):
    w = Warehouse(tmp_path)
    raw = generate_raw()
    w.build(raw=raw, batch_id="old")
    with w.read_snapshot() as reader:
        before = reader.query("SELECT SUM(amount_cents) AS n FROM dwd_orders")
        raw["fact_order"][0]["amount_cents"] += 1234
        w.build(raw=raw,batch_id="new")
        assert reader.current_batch() == "old"
        assert reader.query("SELECT SUM(amount_cents) AS n FROM dwd_orders") == before
        assert w.current_batch() == "new"
        assert w.query("SELECT SUM(amount_cents) AS n FROM dwd_orders") != before


def test_bad_quality_range_is_recorded_without_publication(tmp_path):
    import sqlite3
    w = Warehouse(tmp_path); w.build(batch_id="valid")
    raw = generate_raw(); raw["fact_order"][0]["amount_cents"] = 100000001
    with pytest.raises(ValueError,match="order_amount"):
        w.build(raw=raw,batch_id="invalid")
    assert w.current_batch() == "valid"
    with sqlite3.connect(tmp_path/"registry.sqlite") as con:
        assert con.execute("SELECT status FROM snapshots WHERE batch_id='invalid'").fetchone()[0] == "failed"
        assert con.execute("SELECT passed FROM quality_results WHERE rule='order_amount' ORDER BY rowid DESC").fetchone()[0] == 0
