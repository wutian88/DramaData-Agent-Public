"""Opt-in live integration tests; require the actual HDFS stack, never emulated."""
import os
import subprocess
from pathlib import Path
import pytest
from warehouse.engine import Warehouse

pytestmark = pytest.mark.skipif(os.getenv("RUN_HDFS_TESTS") != "1", reason="requires live HDFS; set RUN_HDFS_TESTS=1")

@pytest.fixture(scope="module")
def live_warehouse():
    w = Warehouse(Path(os.getenv("WAREHOUSE_ROOT","data/warehouse")),storage="hdfs")
    assert w.current_batch(), "Run the HDFS smoke pipeline first"
    return w


def test_reader_can_query_but_cannot_write_sealed_versions_or_read_ods(live_warehouse):
    from warehouse.spark_backend import _hdfs
    status = live_warehouse.status()
    version = status["version"]
    assert live_warehouse.query("SELECT COUNT(*) AS n FROM dwd_users",timeout=30)[0]["n"] > 0
    denied_write = _hdfs(["-touchz",f"/warehouse/snapshots/{version}/forbidden"],user="reader",check=False)
    assert denied_write.returncode != 0 and "Permission denied" in denied_write.stderr
    denied_writer = _hdfs(["-touchz",f"/warehouse/snapshots/{version}/forbidden-writer"],user="warehouse",check=False)
    assert denied_writer.returncode != 0 and "Permission denied" in denied_writer.stderr
    denied_ods = _hdfs(["-ls","/warehouse/ods"],user="reader",check=False)
    assert denied_ods.returncode != 0 and "Permission denied" in denied_ods.stderr
    with pytest.raises(ValueError,match="outside"):
        live_warehouse.query("SELECT * FROM ods_secret.fact_order")


def test_spark_actual_job_group_cancellation(live_warehouse):
    from warehouse.spark_backend import SparkQueryError
    sql = "SELECT SUM(sin(a.amount_cents+b.amount_cents+c.amount_cents+d.amount_cents+e.amount_cents+f.amount_cents)) AS n FROM dwd_orders a CROSS JOIN dwd_orders b CROSS JOIN dwd_orders c CROSS JOIN dwd_orders d CROSS JOIN dwd_orders e CROSS JOIN dwd_orders f"
    with pytest.raises(SparkQueryError) as error:
        # Allow time for Spark preflight so the deadline exercises cancellation of a running job.
        live_warehouse.query(sql, timeout=30)
    assert error.value.cancelled_job_ids, "Need proof that an actual submitted Spark job was cancelled"
    assert live_warehouse.query("SELECT COUNT(*) AS n FROM dwd_users",timeout=30)[0]["n"] > 0


def test_pinned_runtime_version_matrix(live_warehouse):
    def command(args):
        result = subprocess.run(args,capture_output=True,text=True,timeout=60)
        assert result.returncode == 0, result.stderr
        return result.stdout+result.stderr
    python = command(["docker","exec","dramadata-spark","python3","--version"])
    assert "Python 3.11." in python
    spark = command(["docker","exec","dramadata-spark","/opt/spark/bin/spark-submit","--version"])
    assert "version 3.5.3" in spark
    hive = command(["docker","compose","--env-file",".env","-f","infra/docker-compose.yml","exec","-T","metastore","/opt/hive/bin/hive","--version"])
    assert "Hive 3.1.3" in hive
    hadoop = command(["docker","exec","dramadata-namenode","/opt/hadoop/bin/hdfs","version"])
    assert "Hadoop 3.4.1" in hadoop
    jars = command(["docker","exec","dramadata-spark","python3","-c","from pathlib import Path;print([p.name for p in Path('/opt/hive-client-jars').glob('*hive-metastore-3.1.3*.jar')])"])
    assert "hive-metastore-3.1.3" in jars
