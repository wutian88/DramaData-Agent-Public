"""Explicit DWD rules shared by batch backends; no metric templates imported."""
from collections import Counter
from datetime import date
import re
from warehouse.wire import normalize_raw

SCHEMAS = {
 "dwd_users": {"user_id":"VARCHAR", "install_date":"VARCHAR", "install_channel_id":"VARCHAR", "install_campaign_id":"VARCHAR", "region":"VARCHAR"},
 "dwd_activity": {"event_id":"VARCHAR", "user_id":"VARCHAR", "dt":"VARCHAR", "drama_id":"VARCHAR", "event_type":"VARCHAR", "ingest_time":"VARCHAR"},
 "dwd_orders": {"order_id":"VARCHAR", "user_id":"VARCHAR", "amount_cents":"BIGINT", "status":"VARCHAR", "pay_time":"VARCHAR", "dt":"VARCHAR"},
 "dwd_refunds": {"refund_id":"VARCHAR", "order_id":"VARCHAR", "user_id":"VARCHAR", "amount_cents":"BIGINT", "refund_time":"VARCHAR", "dt":"VARCHAR"},
 "dwd_ad_revenue": {"event_id":"VARCHAR", "user_id":"VARCHAR", "drama_id":"VARCHAR", "amount_cents":"BIGINT", "dt":"VARCHAR"},
 "dwd_spend": {"campaign_id":"VARCHAR", "channel_id":"VARCHAR", "dt":"VARCHAR", "spend_cents":"BIGINT", "installs":"BIGINT", "impressions":"BIGINT", "clicks":"BIGINT"}}
SOURCES = dict(zip(SCHEMAS, ['dim_user','fact_play_event','fact_order','fact_refund','fact_ad_revenue','fact_ad_cost']))
KEYS = {"dwd_users": ["user_id"], "dwd_activity":["event_id"], "dwd_orders":["order_id"], "dwd_refunds":["refund_id"], "dwd_ad_revenue":["event_id"], "dwd_spend":["campaign_id","dt"]}


def clean(raw):
    raw=normalize_raw(raw)
    out = {}; hits = Counter(); counts = {}; table_hits = {}
    for table, schema in SCHEMAS.items():
        records = raw.get(SOURCES[table], [])
        seen = set(); good = []
        t_hits = Counter()
        user_keys = {u["user_id"] for u in out.get("dwd_users", [])}
        order_map = {o["order_id"]:o for o in out.get("dwd_orders", [])}
        for row in records:
            r = {k: row.get(k) for k in schema}
            if any(r.get(k) is None for k in KEYS[table]):
                hits["null_key"] += 1; t_hits["null_key"] += 1; continue
            if table == "dwd_refunds":
                order = order_map.get(r["order_id"])
                if order is None or order["status"] not in ("paid", "refunded"):
                    hits["orphan_refund"] += 1; continue
                r["user_id"] = order["user_id"]
            try:
                for k, typ in schema.items():
                    if r[k] is None:
                        raise ValueError("null required")
                    if typ == "BIGINT":
                        if not re.fullmatch(r"[0-9]+",r[k]): raise ValueError("noncanonical integer")
                        r[k] = int(r[k])
                        if r[k] < 0 or r[k]>9223372036854775807: raise ValueError("integer range")
                    else: r[k] = str(r[k])
                for k in ("dt", "install_date"):
                    if k in r:
                        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",r[k]):raise ValueError("noncanonical date")
                        date.fromisoformat(r[k])
                if table == "dwd_orders" and r["status"] not in ("paid", "refunded", "failed"): raise ValueError("status")
                if table == "dwd_activity" and r["event_type"] not in ("play", "complete", "unlock"): raise ValueError("event_type")
                if "user_id" in r and table != "dwd_users" and r["user_id"] not in user_keys: raise ValueError("orphan user")
                if table == "dwd_orders" and r["pay_time"][:10] != r["dt"]: raise ValueError("payment date mismatch")
                if table == "dwd_refunds" and r["refund_time"][:10] != r["dt"]: raise ValueError("refund date mismatch")
            except (ValueError, TypeError, OverflowError):
                hits["invalid_record"] += 1; continue
            key = tuple(r[k] for k in KEYS[table])
            if key in seen:
                hits["deduplicated"] += 1; t_hits["deduplicated"] += 1; continue
            seen.add(key); good.append(r)
        out[table] = good
        counts[table] = {"before": len(records), "after": len(good), "removed":len(records)-len(good)}
        table_hits[table] = dict(t_hits)
    return out, {"rules":dict(hits), "table_rules":table_hits, "row_counts":counts, "deduplicated":hits["deduplicated"]}
