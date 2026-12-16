# SQL guard (M1)

`agent.guard.validate_sql(sql, principal, max_days=93, max_rows=100)` parses the Spark dialect with sqlglot and returns canonical Spark SQL, or raises `GuardError`. Both user SQL and generated templates must call it before execution. AST work is bounded to 2,048 nodes, depth 64, string literals 4,096 characters and numeric literals 64 characters; unsupported resource shapes fail closed. The catalog is deliberately closed: only the six published DWD tables listed in `agent.auth.TABLE_COLUMNS` are admitted. New DWS/ADS tables require an explicit reviewed catalog/policy addition.

## Supported subset

One SELECT, ordered nonrecursive CTEs (including nested CTEs), FROM subqueries, explicit equijoins, WHERE, GROUP BY, HAVING, ORDER BY, DISTINCT, LIMIT, arithmetic, CASE and a small aggregate/date/conditional function allow-list. Functions are listed in `FUNCTIONS` in the implementation. Scalar subqueries, correlated references, UNION/INTERSECT/EXCEPT, recursive CTEs, lateral/table functions, arbitrary windows, query hints, sampling, offsets, paths, qualified external catalogs, DDL/DML and unknown functions are rejected. A narrow ROW_NUMBER window is supported: it must PARTITION BY one or more simple columns and ORDER BY simple columns, with no explicit frame or named window. All referenced window columns undergo the same scope permissions. Other window functions remain denied.

Every SELECT scope resolves all projected, filtered, grouped, joined and ordered columns against authorized relation outputs. Derived outputs are checked at their defining scopes, so alias/CTE wrapping cannot hide forbidden fields. Ambiguous unqualified names are rejected. Wildcard projections are rejected for all roles; COUNT(*) is allowed. Comment markers are rejected conservatively even in literals.

## Scan and join checks

Each physical fact-table occurrence must carry its own WHERE conjunct with literal ISO dates bounding `dt`. BETWEEN, equality, or paired comparisons are accepted, including parenthesized conjuncts. OR branches cannot provide the mandatory bound. Bounds are intersected; reversed ranges and ranges exceeding the configured inclusive day count are rejected. Date expressions and time-of-day strings cannot supply the mandatory interval. Additional dynamic date predicates can narrow a separately proven literal interval. `dwd_users` is the small unique user dimension and has no mandatory scan bound.

Raw fact-to-fact joins are rejected, including through projection CTEs. Each side must independently aggregate and project every GROUP BY key; the JOIN must equate all grouping keys. Scalar aggregate CTEs may join on literal equality (one row per side). Sequential joins can use previously proved key equalities. Raw fact-to-user joins must use the dimension's unique user_id; a simple dimension projection preserves that proof only when it retains user_id. More complex dimension transformations are denied where uniqueness cannot be proved. These checks rely on warehouse quality gates maintaining the declared unique dimension key. They prevent tested fanout shapes, not every possible semantic metric error.

The top-level LIMIT is injected when missing. Every supplied LIMIT must be a positive integer and is capped to max_rows. This does not bound scans, intermediate rows, memory, or execution time.

## Execution boundary and evidence

This module guarantees syntactic subset checks, role/table/column checks, mandatory fact partition bounds, supported grain proofs, and output SQL caps for admitted inputs. It does not itself execute queries, inspect EXPLAIN, cancel Spark jobs, enforce concurrency, enforce output byte limits, or establish published-view/read-only database privileges. Those are independent executor/warehouse responsibilities and must remain enabled. Never treat LIMIT or an EXPLAIN estimate as the sole safety check.

Known risks: parser/version changes, incomplete backend isolation, schema drift, dishonest uniqueness metadata, expensive expressions within admitted intervals, and semantic mistakes such as mathematically incorrect averages. Mitigations: dependency pinning and attack regressions, deny-default catalog updates, read-only published-only backend connections, quality gates, server runtime limits, and independent metric gold checks. The local DuckDB test backend cannot prove Spark/HDFS cancellation or production IAM behavior.

Run `python -m pytest tests/test_guard.py tests/test_auth.py -q`. Cases include legal aggregate/dimension queries, all 12 metric templates at three dimensionalities, hidden/unauthorized relations, every column clause, comment/path/function attacks, OR interval bypass, independent scan bounds, huge LIMIT, raw fanout, incomplete grain joins, nested CTEs and derived-dimension bypasses.


## Spark physical scan preflight

`agent.explain.validate_explain` is a pure standard-library parser for Spark 3.5 EXPLAIN FORMATTED parquet scan detail blocks. The native driver invokes actual EXPLAIN before result execution. Each scan Location must list only canonical HDFS paths inside the selected immutable published snapshot, and every location must be accounted for. ODS, sibling snapshot prefixes, traversal, URI encodings, local paths and unsupported physical scan types are rejected. Guarded Agent calls require each physical fact scan to show literal bounded dt PartitionFilters. Every occurrence, including a repeated table scan, contributes its inclusive day span to a total partition upper bound (default 1,000); each span is at most 93 days. This assumes dt-only daily fact partitioning. OR or uninterpretable physical evidence fails closed.

The byte budget defaults to 1 GB when a byte upper-bound estimate is supplied by the backend. The backend can supply a conservative size of all files in referenced snapshot tables, which overestimates filtered scans and may reject an otherwise affordable query. If the helper receives no estimate it explicitly reports byte_estimate_available=false; it does not claim to have enforced an unknown byte count. The precheck supplements the mandatory AST interval proof, runtime timeout/cancellation and result caps. Parser fixtures test the helper; only native driver runs establish actual Spark-plan compatibility.

`Warehouse.query(..., guarded=True)` distinguishes Agent requests from trusted internal gold/reconciliation reads. Every Agent execution path sets it and revalidates its SQL before backend execution. Trusted internal `guarded=False` queries can read full published tables for independent checks; this is not a public request parameter and grants no external file/catalog access. Published-only Spark temporary views, isolated reader catalog and HDFS reader filesystem permissions are separate backend controls. The published snapshot URI must come from the server publication registry, never the user request.

The final additional attack regressions cover recursive unknown/qualified tables, hidden nested selects, qualified column catalogs, repeated JOIN conditions that fail to connect the new dimension alias, oversized AST/depth/literals, per-scan physical intervals, multiple location paths and timestamp prefixes. Narrow windows preserve raw fact lineage: ROW_NUMBER does not count as preaggregation and cannot authorize raw fact joins.

M1.1拒绝GROUP BY ALL、ROLLUP、CUBE、GROUPING SETS及其它不支持的Group参数；标量聚合仅在无GROUP且有聚合函数时推导。计算表达式别名不得与任何物理列同名；同名直接授权列投影允许。别名解析不允许藏于函数或窗口内；合法ORDER BY revenue等裸别名保留。F1/F4修复前DuckDB/Spark反例均有独立核验输出。
