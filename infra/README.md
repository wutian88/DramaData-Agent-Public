# HDFS / Hive / Spark development stack

Set METASTORE_PASSWORD in repository .env, then run from repository root:

```
make pull
make up
python -m warehouse.runner pipeline --storage hdfs --profile smoke
python -m warehouse.runner reconcile --storage hdfs
```

`make pull` (`python -m scripts.infra pull`) downloads base images and builds the two custom images. `make up` uses `--no-build --pull never`; startup never downloads images or Maven artifacts. The Spark image bundles Hive3.1.3 libraries and its commons-collections dependency from the pinned official Hive image. Its build runs a real embedded-Hive query with `RUN --network=none` to verify path-mode client compatibility. Runtime uses `spark.sql.hive.metastore.jars=path`, so no Maven resolution occurs during verification.

Verified runtime matrix: Python3.11.11, Apache Spark3.5.3, Java17.0.21, Hive Metastore/client3.1.3, Hadoop3.4.1, PostgreSQL16.4. Spark, Hive and Python build bases also pin the observed image digests. One NameNode/DataNode uses replication=1. Volumes persist HDFS blocks, namespace and the PostgreSQL metastore. Spark runs genuine local[2] computation inside the driver container against HDFS/Hive; there is no local-storage fallback. The default network has an explicit hyphenated name because Hive3 canonical thrift URI parsing rejects Docker's underscore-containing default network hostname.

Build workers run as non-root OS/Hadoop user warehouse. Query workers run as non-root OS/Hadoop user reader, never enable Hive support, and create only temporary views for tables in one pinned published Parquet snapshot. HDFS permissions are enabled. ODS/staging directories are writer-private; the publication controller grants read access only after quality succeeds and seals versions as root:readers (directories550, files440). The sticky root-owned snapshots parent also prevents the writer from deleting sealed versions. Native canary and integration tests proved read access, reader/writer write denial, writer delete denial and reader ODS denial.

These are development authorization boundaries, not Kerberos-backed multi-tenant IAM. Hadoop SIMPLE authentication trusts identities from trusted cluster clients. Docker/cluster administrators can impersonate users. The read-only application source mount is not a general OS sandbox; SQL AST/function restrictions remain mandatory. The reader has no Hive catalog connection; the deployment does not expose a separately authorized read-only Hive endpoint.

Actual smoke execution completed ODS/DWD/DWS/ADS, quality, publication and independent persisted-DWD reconciliation with difference0 cents; the latest complete gate is recorded separately by make verify. User-day and campaign-day SQL aggregate each source to its common grain, UNION ALL the aggregates, then reduce once. User-day active/new flags use MAX; financial-only and install-only rows do not inflate DAU. The previous repeated-CTE plan hung in an isolated native Spark reproduction; AQE and Hive-catalog-only hypotheses were rejected. AQE remains disabled for the small, fixed-partition demonstration configuration, without a claim that disabling it fixed the old plan.

Allocate >=6GB Docker RAM, 4 CPUs and >=20GB disk for smoke; full simulation needs more. Published snapshots are retained without automatic garbage collection. This single-node stack has no high availability. No volumes need deletion to rerun the pipeline.

Configuration references: [Apache Hive Docker instructions](https://hub.docker.com/r/apache/hive), [Apache Spark Docker source](https://github.com/apache/spark-docker), [Spark Hive integration](https://spark.apache.org/docs/3.5.3/sql-data-sources-hive-tables.html). Versions are reproducibility targets, not a claim to be newest.
