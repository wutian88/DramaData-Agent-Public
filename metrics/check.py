from metrics.catalog import result_type
"""Executable schema, field-reference, guard and independent-value metric gate."""
import argparse,tempfile
from pathlib import Path
from metrics.catalog import catalog,validate_catalog,generate_docs
from metrics.sql import metric_sql

def check_metrics(warehouse):
    from agent.auth import Principal
    from agent.guard import validate_sql
    from eval.gold.compute import compute,read_dwd
    from eval.compare import compare_rows
    errors=validate_catalog();count=0
    data=read_dwd(warehouse);asof=warehouse.status()['data_as_of']
    for metric in catalog:
        for start,end in [('2026-01-01','2026-01-07'),('2026-01-01',asof),(asof,asof)]:
            for dimension in [None,'dt','install_channel','install_campaign']:
                try:
                    sql=metric_sql(metric,start,end,dimension,asof)
                    safe=validate_sql(sql,Principal('metric-check','admin'))
                    actual=warehouse.query(safe)
                    from eval.gold.m21 import compute as p1_gold
                    from metrics.catalog import P1_CONTRACTS
                    expected=(p1_gold if metric in P1_CONTRACTS else compute)(data,metric,start,end,asof,dimension)
                    kind=result_type(metric) if metric is not None else None
                    if not compare_rows(actual,expected,kind):errors.append(dict(metric=metric,dimension=dimension,start=start,end=end,actual=actual,expected=expected))
                    count+=1
                except Exception as exc:errors.append(dict(metric=metric,dimension=dimension,error=str(exc)))
    generate_docs()
    return dict(checked=count,errors=errors,passed=not errors)

def main():
    from warehouse.engine import Warehouse
    import json
    parser=argparse.ArgumentParser();parser.add_argument('--root');args=parser.parse_args()
    # Root path is optional; metric checks use an isolated deterministic local fixture.
    with tempfile.TemporaryDirectory(prefix='dramadata-metric-') as temp:
        warehouse=Warehouse(Path(args.root or temp),storage='local')
        if not warehouse.current_batch():warehouse.build(profile='smoke',batch_id='metric-check')
        report=check_metrics(warehouse)
        print(json.dumps(report,ensure_ascii=False,indent=2))
        if not report['passed']:raise SystemExit(1)

if __name__=='__main__': main()
