import pytest
from agent.explain import validate_explain, ExplainError

SNAPSHOT='hdfs://namenode:8020/warehouse/snapshots/vtest'

def plan(table='dwd_orders',filters='[isnotnull(dt#42), (dt#42 >= 2026-01-01), (dt#42 <= 2026-01-07)]',location=None):
    return f'''== Physical Plan ==
* Scan parquet (1)

(1) Scan parquet
Output [2]: [user_id#41, dt#42]
Location: InMemoryFileIndex [1 paths][{location or SNAPSHOT+'/'+table}]
PartitionFilters: {filters}
ReadSchema: struct<user_id:string>
'''

def test_native_plan_parser_bounded_scan_and_estimate():
    report=validate_explain(plan(),SNAPSHOT,{'dwd_orders'},estimated_scan_bytes=100)
    assert report['scan_count']==1
    assert report['partition_upper_bound']==7
    assert report['estimated_scan_bytes']==100

def test_small_user_dimension_does_not_require_date_filter():
    assert validate_explain(plan('dwd_users','[]'),SNAPSHOT,set())

@pytest.mark.parametrize('text',[
 plan(filters='[]'),
 plan(filters='[(dt#42 >= 2026-01-01)]'),
 plan(filters='[(dt#42 >= 2025-01-01), (dt#42 <= 2026-01-01)]'),
 plan(filters='[OR((dt#42 >= 2026-01-01), (dt#42 <= 2026-01-07))]'),
 plan(location='hdfs://namenode:8020/warehouse/ods/vtest/dwd_orders'),
 plan(location=SNAPSHOT+'evil/dwd_orders'),
 plan(location=SNAPSHOT+'/../other/dwd_orders'),
 plan('secret_finance'),
 '== Physical Plan ==\nLocalTableScan [secret]',
])
def test_deny_missing_scope_partition_or_external_scan(text):
    with pytest.raises(ExplainError): validate_explain(text,SNAPSHOT,{'dwd_orders'})

def test_budget_each_scan_including_repeated_self_scan():
    with pytest.raises(ExplainError): validate_explain(plan()+plan(),SNAPSHOT,{'dwd_orders'},max_scan_partitions=10)
    with pytest.raises(ExplainError): validate_explain(plan(),SNAPSHOT,{'dwd_orders'},estimated_scan_bytes=1001,max_scan_bytes=1000)

def test_dimension_only_and_constant_plans_without_fact_scans():
    assert validate_explain('== Physical Plan ==\nLocalTableScan <empty>',SNAPSHOT,set())


def test_unfiltered_second_fact_scan_is_not_hidden_by_filtered_first():
    with pytest.raises(ExplainError): validate_explain(plan()+plan(filters='[]'),SNAPSHOT,{'dwd_orders'})

@pytest.mark.parametrize('location',[
 SNAPSHOT+'/dwd_orders, file:///tmp/private',
 SNAPSHOT+'/dwd_orders, /tmp/private',
 SNAPSHOT+'/dwd_orders, hdfs://other:8020/warehouse/snapshots/vtest/dwd_orders',
])
def test_every_location_in_filescan_must_be_checked(location):
    with pytest.raises(ExplainError): validate_explain(plan(location=location),SNAPSHOT,{'dwd_orders'})

def test_literal_partition_timestamp_prefix_is_not_date_evidence():
    with pytest.raises(ExplainError): validate_explain(plan(filters="[(dt#42 >= 2026-01-01), (dt#42 <= '2026-01-07 23:59:59')]"),SNAPSHOT,{'dwd_orders'})
