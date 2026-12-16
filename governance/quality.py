"""YAML-driven quality checks; evaluated on staged data before publication."""
from collections import Counter
from pathlib import Path
import yaml


def evaluate(tables, config=None):
    config = config or Path(__file__).with_name("quality.yaml")
    rules = yaml.safe_load(Path(config).read_text(encoding="utf-8"))["rules"]
    results = []
    for rule in rules:
        rows = tables[rule["table"]]; kind = rule["kind"]
        if kind == "unique":
            count = len(rows)-len({tuple(r.get(c) for c in rule["columns"]) for r in rows}); passed = count == 0
        elif kind == "null_rate":
            count = sum(r.get(rule["column"]) is None for r in rows)/max(1, len(rows)); passed = count <= rule["max"]
        elif kind == "range":
            count = sum(not rule["min"] <= r[rule["column"]] <= rule["max"] for r in rows); passed = count == 0
        elif kind == "daily_change":
            daily = Counter(r[rule["column"]] for r in rows)
            values = [daily[d] for d in sorted(daily)]
            count = max([abs(b-a)/max(1, a) for a,b in zip(values, values[1:])] or [0]); passed = count <= rule["max"]
        else: raise ValueError(f"Unknown quality rule: {kind}")
        results.append({"rule":rule["name"], "passed":passed, "observed":count})
    # Cross-row finance constraint catches multiple partial refunds exceeding the order.
    refunds = Counter()
    for r in tables["dwd_refunds"]: refunds[r["order_id"]] += r["amount_cents"]
    amounts = {r["order_id"]:r["amount_cents"] for r in tables["dwd_orders"]}
    errors = sum(v > amounts[k] for k,v in refunds.items())
    results.append({"rule":"refund_not_above_payment", "passed": errors == 0, "observed":errors})
    return results


def reconcile(tables, actual_ads):
    # Independent Python accounting path, no warehouse transformation or metric SQL.
    gross = sum(r["amount_cents"] for r in tables["dwd_orders"] if r["status"] in ("paid", "refunded"))
    refund = sum(r["amount_cents"] for r in tables["dwd_refunds"])
    expected = gross-refund
    actual = sum(r["net_pay_cents"] for r in actual_ads)
    by_date = Counter()
    for r in tables["dwd_orders"]:
        if r["status"] in ("paid", "refunded"): by_date[r["dt"]] += r["amount_cents"]
    for r in tables["dwd_refunds"]: by_date[r["dt"]] -= r["amount_cents"]
    actual_dates = {r["dt"]:r["net_pay_cents"] for r in actual_ads}
    mismatches = {dt: {"expected":v, "actual":actual_dates.get(dt,0)} for dt in set(by_date)|set(actual_dates) for v in [by_date.get(dt,0)] if v != actual_dates.get(dt,0)}
    return {"expected_cents":expected, "actual_cents":actual, "difference_cents":actual-expected, "date_mismatches":mismatches, "passed":actual == expected and not mismatches}
