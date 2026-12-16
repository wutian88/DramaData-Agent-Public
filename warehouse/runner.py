"""Command line entry points for the warehouse and its dependency DAG."""
import argparse
import json
import os
from pathlib import Path
from governance.scheduler import Task,run_dag
from simulator.generate import generate_raw
from warehouse.engine import Warehouse


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command",choices=["pipeline","reconcile","status"])
    parser.add_argument("--storage",default=os.getenv("STORAGE","hdfs"),choices=["local","hdfs"])
    parser.add_argument("--profile",default="smoke")
    parser.add_argument("--root",default=os.getenv("WAREHOUSE_ROOT","data/warehouse"))
    args = parser.parse_args()
    warehouse = Warehouse(Path(args.root),storage=args.storage)
    if args.command == "pipeline":
        state = {}
        tasks = [Task("simulator",lambda:state.update(raw=generate_raw(args.profile)),retries=0),
                 Task("warehouse_ods_dwd_dws_ads_quality_reconcile_publish",lambda:warehouse.build(profile=args.profile,raw=state["raw"]),dependencies=("simulator",),retries=1)]
        result = run_dag(tasks,Path(args.root))[tasks[-1].name]
    elif args.command == "reconcile":
        # Recompute against persisted published DWD using an independent Python path.
        from governance.quality import reconcile
        from warehouse.clean import SCHEMAS
        with warehouse.read_snapshot() as view:
            names = list(SCHEMAS)
            rows = view.query_many([f"SELECT * FROM {name}" for name in names]+["SELECT * FROM ads_daily"],timeout=60)
            tables = dict(zip(names,rows[:-1]))
            result = reconcile(tables,rows[-1])
        if not result["passed"]: raise SystemExit("Reconciliation failed: "+json.dumps(result))
    else: result = warehouse.status()
    print(json.dumps(result,indent=2,ensure_ascii=False))

if __name__ == "__main__": main()
