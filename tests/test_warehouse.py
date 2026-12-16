from pathlib import Path
import pytest
from simulator.generate import generate_raw
from warehouse.engine import Warehouse


def test_deterministic_simulator():
    assert generate_raw(seed=4) == generate_raw(seed=4)
    assert generate_raw(seed=4) != generate_raw(seed=5)


def test_build_dedup_idempotence_and_reconciliation(tmp_path):
    w = Warehouse(tmp_path)
    raw = generate_raw()
    raw["fact_order"].append(dict(raw["fact_order"][0]))
    result = w.build(raw=raw, batch_id="one")
    rows = w.query("SELECT * FROM ads_daily ORDER BY dt")
    assert result["reconciliation"]["difference_cents"] == 0
    assert result["quality"]["deduplicated"] >= 1
    w.build(raw=raw, batch_id="one")
    assert rows == w.query("SELECT * FROM ads_daily ORDER BY dt")


def test_partial_refunds_do_not_amplify_gross(tmp_path):
    w = Warehouse(tmp_path)
    raw = generate_raw()
    order = next(o for o in raw["fact_order"] if o["status"] in ("paid", "refunded"))
    raw["fact_refund"] = [{"refund_id": "r1", "order_id": order["order_id"], "amount_cents": 10, "refund_time": order["pay_time"], "dt": order["dt"]}, {"refund_id": "r2", "order_id": order["order_id"], "amount_cents": 20, "refund_time": order["pay_time"], "dt": order["dt"]}]
    w.build(raw=raw)
    expected = sum(o["amount_cents"] for o in raw["fact_order"] if o["status"] in ("paid", "refunded"))
    assert w.query("SELECT SUM(gross_pay_cents) AS n FROM ads_daily")[0]["n"] == expected
    assert w.query("SELECT SUM(refund_cents) AS n FROM ads_daily")[0]["n"] == 30


def test_late_event_recomputes_recent_partition(tmp_path):
    w = Warehouse(tmp_path)
    raw = generate_raw()
    w.build(raw=raw)
    dt = w.status()["data_as_of"]
    before = w.query(f"SELECT COUNT(*) AS n FROM dwd_activity WHERE dt='{dt}'")[0]["n"]
    from datetime import date,timedelta
    ingest_dt = (date.fromisoformat(dt)+timedelta(days=2)).isoformat()
    late = dict(raw["fact_play_event"][0], event_id="late-unique", dt=dt, event_time=dt+"T01:00:00", ingest_time=ingest_dt+"T23:00:00")
    raw["fact_play_event"].append(late)
    w.build(raw=raw)
    assert w.query(f"SELECT COUNT(*) AS n FROM dwd_activity WHERE dt='{dt}'")[0]["n"] == before+1


def test_query_is_read_only_and_bounded(tmp_path):
    w = Warehouse(tmp_path); w.build()
    with pytest.raises(Exception):
        w.query("DELETE FROM dwd_users")
    with pytest.raises(Exception):
        w.query("SELECT * FROM dwd_users", max_rows=1)


def test_independent_reconciliation_detects_tampered_ads():
    from warehouse.clean import clean
    from governance.quality import reconcile
    tables,_ = clean(generate_raw())
    result = reconcile(tables,[{"dt":"2026-01-14","net_pay_cents":999999}])
    assert not result["passed"]
    assert result["difference_cents"] != 0


def test_quality_and_scheduler_retry_alert(tmp_path):
    from governance.scheduler import Task,run_dag
    state = {"attempt":0}
    def flaky():
        state["attempt"] += 1
        if state["attempt"] == 1: raise ValueError("temporary")
        return 42
    assert run_dag([Task("one",flaky,retries=1),Task("two",lambda:3,dependencies=("one",))],tmp_path)["one"] == 42
    with pytest.raises(ValueError):
        run_dag([Task("failure",lambda:(_ for _ in ()).throw(ValueError("broken")),retries=0)],tmp_path)
    assert "broken" in (tmp_path/"alerts.jsonl").read_text()


def test_running_duckdb_job_is_interrupted(tmp_path):
    import duckdb
    import time
    w = Warehouse(tmp_path); w.build()
    sql = "SELECT SUM(sin(a.amount_cents+b.amount_cents+c.amount_cents+d.amount_cents+e.amount_cents)) AS n FROM dwd_orders a CROSS JOIN dwd_orders b CROSS JOIN dwd_orders c CROSS JOIN dwd_orders d CROSS JOIN dwd_orders e"
    started = time.monotonic()
    with pytest.raises(duckdb.InterruptException):
        w.query(sql,timeout=0.5)
    assert time.monotonic()-started < 3
    assert w.query("SELECT COUNT(*) AS n FROM dwd_orders")[0]["n"] > 0


def test_simulator_parquet_and_dirty_statistics(tmp_path):
    from simulator.generate import write_parquet
    from warehouse.clean import clean
    raw = generate_raw(dirty_ratio=0.05,late_ratio=0.2)
    stats = write_parquet(raw,tmp_path/"raw")
    assert stats["tables"]["fact_play_event"]["duplicate_rows"] > 0
    assert stats["tables"]["fact_order"]["negative_amount_records"] > 0
    assert stats["late_events"] > 0
    assert list((tmp_path/"raw"/"fact_play_event").glob("dt=*/*.parquet"))
    _, report = clean(raw)
    assert report["deduplicated"] > 0
    assert report["rules"]["invalid_record"] > 0


def test_financial_only_user_day_is_not_active(tmp_path):
    raw=generate_raw()
    uid=raw["fact_order"][0]["user_id"]
    raw["fact_play_event"]=[r for r in raw["fact_play_event"] if r["user_id"] != uid]
    w=Warehouse(tmp_path);w.build(raw=raw)
    days=w.query(f"SELECT active,gross_pay_cents FROM dws_user_daily WHERE user_id='{uid}'",max_rows=100)
    assert days and all(r["active"]==0 for r in days)
    assert sum(r["gross_pay_cents"] for r in days)==sum(r["amount_cents"] for r in raw["fact_order"] if r["user_id"]==uid and r["status"] in ("paid","refunded"))


def test_install_only_user_day_and_immature_cohort(tmp_path):
    raw=generate_raw()
    raw["dim_user"].append({"user_id":"install-only","install_date":"2026-01-14","install_channel_id":"ch0","install_campaign_id":"cp0","region":"test","dt":"2026-01-14"})
    cost=next(r for r in raw["fact_ad_cost"] if r["campaign_id"]=="cp0" and r["dt"]=="2026-01-14")
    cost["installs"]+=1;cost["spend_cents"]+=100
    w=Warehouse(tmp_path);w.build(raw=raw)
    assert w.query("SELECT active,is_new,gross_pay_cents,ad_revenue_cents FROM dws_user_daily WHERE user_id='install-only'")==[{"active":0,"is_new":1,"gross_pay_cents":0,"ad_revenue_cents":0}]
    assert w.query("SELECT mature,roas_d7 FROM ads_cohort_roas WHERE install_date='2026-01-14' AND campaign_id='cp0'")==[{"mature":False,"roas_d7":None}]
