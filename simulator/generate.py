"""Seeded simulated short-drama business data. No real customer data."""
from __future__ import annotations
import argparse
import json
import random
from datetime import date, timedelta
from pathlib import Path

PROFILES = {"smoke": (48, 14, 6, 600), "demo": (1000, 30, 40, 30000), "full": (50000, 90, 200, 2000000)}


def generate_raw(profile="smoke", seed=42, *, users=None, days=None, dramas=None, events=None,
                 dirty_ratio=0.0, late_ratio=0.08):
    if profile not in PROFILES:
        raise ValueError(f"Unknown simulation profile: {profile}")
    n, span, nd, ne = PROFILES[profile]
    n, span, nd, ne = users or n, days or span, dramas or nd, events or ne
    if not 0 <= dirty_ratio <= 1 or not 0 <= late_ratio <= 1:
        raise ValueError("ratios must be in [0, 1]")
    rng = random.Random(seed)
    start = date(2026, 1, 1)
    dates = [(start + timedelta(days=i)).isoformat() for i in range(span)]
    raw = {k: [] for k in ["dim_drama", "dim_episode", "dim_user", "dim_channel", "dim_campaign", "fact_play_event", "fact_order", "fact_refund", "fact_ad_revenue", "fact_ad_cost", "fact_settlement"]}
    for j in range(3):
        raw["dim_channel"].append({"channel_id": f"ch{j}", "channel_name": ["自然", "信息流", "搜索"][j], "dt": dates[0]})
        raw["dim_campaign"].append({"campaign_id": f"cp{j}", "channel_id": f"ch{j}", "campaign_name": f"计划{j}", "dt": dates[0]})
    for j in range(nd):
        raw["dim_drama"].append({"drama_id": f"d{j}", "title": f"模拟短剧{j}", "genre": ["都市", "古装", "悬疑"][j%3], "dt": dates[0]})
        for e in range(1, 11):
            raw["dim_episode"].append({"episode_id": f"d{j}e{e}", "drama_id": f"d{j}", "episode_no": e, "dt": dates[0]})
    for j in range(n):
        channel = rng.randrange(3)
        install = dates[rng.randrange(max(1, span-7))]
        raw["dim_user"].append({"user_id": f"u{j}", "install_date": install, "install_channel_id": f"ch{channel}", "install_campaign_id": f"cp{channel}", "region": ["华东", "华北", "华南"][j%3], "dt": install})
    for j in range(ne):
        u = rng.choice(raw["dim_user"])
        install_idx = dates.index(u["install_date"])
        dt = dates[rng.randrange(install_idx, span)]
        delay = rng.randint(1, 3) if rng.random() < late_ratio else 0
        ingest = (date.fromisoformat(dt) + timedelta(days=delay)).isoformat()+"T23:00:00"
        drama = f"d{rng.randrange(nd)}"
        raw["fact_play_event"].append({"event_id": f"e{j}", "user_id": u["user_id"], "drama_id": drama, "event_type": rng.choices(["play", "complete", "unlock"], [7,2,1])[0], "event_time": dt+"T12:00:00", "ingest_time": ingest, "dt": dt})
    # One payment opportunity per active user-day. Channel changes conversion and ticket size.
    active = sorted({(e["user_id"], e["dt"]) for e in raw["fact_play_event"]})
    ud = {u["user_id"]: u for u in raw["dim_user"]}
    for uid, dt in active:
        ch = int(ud[uid]["install_channel_id"][-1])
        raw["fact_ad_revenue"].append({"event_id": f"ar{len(raw['fact_ad_revenue'])}", "user_id": uid, "drama_id": f"d{rng.randrange(nd)}", "amount_cents": rng.randint(1, 12)*(ch+1), "dt": dt})
        if rng.random() < [0.08, 0.16, 0.32][ch]:
            amount = rng.choice([600, 1200, 3000])*(ch+1)
            status = "failed" if rng.random() < 0.05 else "paid"
            oid = f"o{len(raw['fact_order'])}"
            order = {"order_id": oid, "user_id": uid, "amount_cents": amount, "status": status, "pay_time": dt+"T15:00:00", "dt": dt}
            raw["fact_order"].append(order)
            if status == "paid" and rng.random() < 0.12:
                order["status"] = "refunded"
                refund_dt = min(date.fromisoformat(dt)+timedelta(days=1), date.fromisoformat(dates[-1])).isoformat()
                for k in range(2):
                    raw["fact_refund"].append({"refund_id": f"r{len(raw['fact_refund'])}", "order_id": oid, "amount_cents": amount//4, "refund_time": refund_dt+"T18:00:00", "dt": refund_dt})
    for dt in dates:
        for ch in range(3):
            installs = sum(u["install_date"] == dt and u["install_channel_id"] == f"ch{ch}" for u in raw["dim_user"])
            raw["fact_ad_cost"].append({"campaign_id": f"cp{ch}", "channel_id": f"ch{ch}", "dt": dt, "spend_cents": installs*[100, 600, 350][ch], "installs": installs, "impressions": installs*100, "clicks": installs*7})
    for d in raw["dim_drama"]:
        raw["fact_settlement"].append({"settlement_id": "s"+d["drama_id"], "drama_id": d["drama_id"], "amount_cents": rng.randint(0, 1000), "dt": dates[-1]})
    for table in ("fact_play_event", "fact_order", "fact_ad_revenue"):
        rows = raw[table]
        count = int(len(rows)*dirty_ratio)
        for j in range(count):
            duplicate = dict(rows[j]); rows.append(duplicate)
            dirty = dict(rows[j])
            if "amount_cents" in dirty:
                dirty["amount_cents"] = -10
                key = "order_id" if table == "fact_order" else "event_id"
                dirty[key] = "dirty-"+str(j)
            else:
                dirty["event_id"] = "dirty-"+str(j); dirty["user_id"] = None
            rows.append(dirty)
    return raw


def write_parquet(raw, root):
    """Write raw records without cleaning, partitioned by event date."""
    import duckdb
    root = Path(root); root.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    stats = {"tables": {}, "late_events": 0}
    for table, rows in raw.items():
        if not rows: continue
        path = root/(table+".json")
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        dest = str((root/table).resolve()).replace("'", "''")
        source = str(path.resolve()).replace("'", "''")
        con.execute(f"COPY (SELECT * FROM read_json_auto('{source}')) TO '{dest}' (FORMAT PARQUET, PARTITION_BY(dt), OVERWRITE_OR_IGNORE)")
        path.unlink()
        stats["tables"][table] = {"rows":len(rows),
            "duplicate_rows":len(rows)-len({json.dumps(r,sort_keys=True) for r in rows}),
            "null_records":sum(any(v is None for v in r.values()) for r in rows),
            "negative_amount_records":sum(r.get("amount_cents",0)<0 for r in rows)}
    stats["late_events"] = sum(e["ingest_time"][:10] > e["event_time"][:10] for e in raw["fact_play_event"])
    (root/"injection_stats.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
    con.close()
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(); parser.add_argument("--profile", default="smoke"); parser.add_argument("--output", default="data/raw"); parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(); print(json.dumps(write_parquet(generate_raw(args.profile, args.seed), args.output), ensure_ascii=False))
