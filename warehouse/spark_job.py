"""Runs ONLY inside the pinned Spark container; HDFS and Hive are mandatory."""
import json
import sys
import threading
import time
import uuid
from pathlib import Path
from decimal import Decimal
from datetime import date,datetime
from pyspark.sql import SparkSession
from pyspark.sql.types import StructType,StructField,StringType,LongType
from warehouse.clean import SCHEMAS, SOURCES
from warehouse.transforms import statements
from warehouse.dwd_sql import dwd_sql
from warehouse.spark_errors import serialize_spark_error


def json_value(value):
    if isinstance(value,Decimal): return float(value)
    if isinstance(value,(date,datetime)): return value.isoformat()
    raise TypeError(f"Unsupported JSON value: {type(value)}")


def execute_query(base,payload,output):
    spark = base.newSession()
    cancelled_job_ids = set()
    group = "query_"+uuid.uuid4().hex
    spark.sparkContext.setJobGroup(group,"bounded agent query",interruptOnCancel=True)
    deadline = time.monotonic()+payload["timeout"]
    finished = threading.Event()
    expired = threading.Event()
    cancelled_job_ids = set()
    def cancel_group():
        expired.set()
        while not finished.is_set():
            tracker = spark.sparkContext.statusTracker()
            for job_id in tracker.getJobIdsForGroup(group):
                info = tracker.getJobInfo(job_id)
                if info is not None and info.status == "RUNNING": cancelled_job_ids.add(job_id)
            spark.sparkContext.cancelJobGroup(group)
            finished.wait(0.1)
    cancel = threading.Timer(payload["timeout"],cancel_group)
    cancel.daemon=True; cancel.start()
    try:
        import re
        import sqlglot
        from sqlglot import exp
        database = payload["database"]
        if not re.fullmatch(r"snapshot_v[0-9a-f]{32}",database): raise ValueError("Invalid published snapshot")
        snapshot_path = "hdfs://namenode:8020/warehouse/snapshots/"+database.removeprefix("snapshot_")
        parsed = sqlglot.parse(payload["sql"],read="spark")
        if len(parsed)!=1 or not isinstance(parsed[0],exp.Query) or parsed[0].find(exp.Into): raise ValueError("Read-only SELECT required")
        allowed = set(SCHEMAS)|set(statements())
        ctes = {c.alias_or_name.lower() for c in parsed[0].find_all(exp.CTE)}
        refs = set()
        for table in parsed[0].find_all(exp.Table):
            if table.db or table.catalog or table.name.lower() not in allowed|ctes:
                raise ValueError("Query references outside published snapshot")
            if table.name.lower() in allowed: refs.add(table.name.lower())
        if payload.get("guarded"):
            from agent.guard import validate_sql
            from agent.auth import Principal
            payload["sql"] = validate_sql(payload["sql"],Principal("runtime-reader","admin"),max_rows=payload["max_rows"])
        for table in refs:
            spark.read.parquet(snapshot_path+"/"+table).createOrReplaceTempView(table)
        plan = "\n".join(r[0] for r in spark.sql("EXPLAIN FORMATTED "+payload["sql"]).collect())
        Path(output).with_suffix(".explain.txt").write_text(plan,encoding="utf-8")
        from agent.explain import validate_explain
        required = {t for t in refs if t.startswith("dwd_") and t != "dwd_users"} if payload.get("guarded") else set()
        jvm = spark.sparkContext._jvm
        conf = spark.sparkContext._jsc.hadoopConfiguration()
        fs = jvm.org.apache.hadoop.fs.FileSystem.get(conf)
        preflight = validate_explain(plan,expected_snapshot=snapshot_path,required_partition_tables=required)
        size_by_table = {t:fs.getContentSummary(jvm.org.apache.hadoop.fs.Path(snapshot_path+"/"+t)).getLength() for t in refs}
        estimated_bytes = sum(size_by_table[scan["table"]] for scan in preflight["scans"])
        preflight = validate_explain(plan,expected_snapshot=snapshot_path,required_partition_tables=required,estimated_scan_bytes=estimated_bytes)
        if expired.is_set() or time.monotonic()>=deadline: raise TimeoutError("Query preflight timeout exceeded")

        # Caller has checked AST and catalog. LIMIT bounds transfer; job group bounds runtime.
        rows = [r.asDict(recursive=True) for r in spark.sql(payload["sql"]).limit(payload["max_rows"]+1).collect()]
        if expired.is_set() or time.monotonic()>=deadline: raise TimeoutError("Query timeout exceeded")
        if len(rows)>payload["max_rows"]: raise ValueError("Result row limit exceeded")
        if len(json.dumps(rows,default=json_value,ensure_ascii=False).encode())>payload["max_bytes"]: raise ValueError("Result byte limit exceeded")
        response = {"rows":rows,"preflight":preflight,"explain_plan":plan}
        return response
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return serialize_spark_error(exc,cancelled_job_ids)
    finally:
        finished.set(); cancel.cancel()
        if cancel.ident is not None: cancel.join(timeout=2)
        spark.sparkContext.setLocalProperty("spark.jobGroup.id",None)


def main(request,output):
    payload = json.loads(Path(request).read_text(encoding="utf-8"))
    builder = SparkSession.builder.appName("DramaDataWarehouse")
    if payload["action"] == "build":
        builder = builder.enableHiveSupport()
    else:
        # Reader never connects to Hive; only this pinned snapshot is registered locally.
        builder = builder.config("spark.sql.catalogImplementation","in-memory")
    spark = builder.getOrCreate()
    spark.sparkContext.setLogLevel("WARN")
    try:
        if payload["action"] == "build":
            version = payload["version"]
            db = "snapshot_"+version
            ods = "ods_"+version
            spark.sql(f"CREATE DATABASE {ods} LOCATION 'hdfs://namenode:8020/warehouse/ods/{version}'")
            spark.sql(f"CREATE DATABASE {db} LOCATION 'hdfs://namenode:8020/warehouse/snapshots/{version}'")
            for table,rows in payload["raw"].items():
                print(f"WAREHOUSE_STAGE ODS {table}",flush=True)
                if not rows: continue
                # Persist raw ODS, including dirty/null/duplicate source records.
                required=set().union(*(set(SCHEMAS[name]) for name,source in SOURCES.items() if source==table))
                columns=sorted((required | set().union(*(row.keys() for row in rows)))-{'_ingest_seq'})
                raw_schema=StructType([StructField(k,StringType(),True) for k in columns]+[StructField('_ingest_seq',LongType(),False)])
                frame = spark.createDataFrame([dict(row,_ingest_seq=i) for i,row in enumerate(rows)],schema=raw_schema)
                writer = frame.write.mode("overwrite").format("parquet")
                if "dt" in frame.columns: writer = writer.partitionBy("dt")
                writer.option("path",f"hdfs://namenode:8020/warehouse/ods/{version}/{table}").saveAsTable(f"{ods}.{table}")
            spark.catalog.setCurrentDatabase(db)
            for table,schema in SCHEMAS.items():
                print(f"WAREHOUSE_STAGE DWD {table}",flush=True)
                st = StructType([StructField(k,LongType() if typ=="BIGINT" else StringType(),False) for k,typ in schema.items()])
                if payload["raw"].get(SOURCES[table]):
                    frame = spark.sql(dwd_sql(table,ods))
                else:
                    frame = spark.createDataFrame([],schema=st)
                writer = frame.write.mode("overwrite").format("parquet")
                if "dt" in schema: writer = writer.partitionBy("dt")
                writer.option("path",f"hdfs://namenode:8020/warehouse/snapshots/{version}/{table}").saveAsTable(table)
            sqls = statements("spark",payload["data_as_of"])
            for table,sql in sqls.items():
                print(f"WAREHOUSE_STAGE DWS_ADS {table}",flush=True)
                frame = spark.sql(sql)
                writer = frame.write.mode("overwrite").format("parquet")
                if "dt" in frame.columns: writer = writer.partitionBy("dt")
                writer.option("path",f"hdfs://namenode:8020/warehouse/snapshots/{version}/{table}").saveAsTable(table)
            from warehouse.equivalence import fingerprint
            for name,schema in SCHEMAS.items():
                if set(spark.table(name).columns)!=set(schema):
                    raise ValueError('quality: unexpected Spark DWD columns: '+name)
            dwd_fingerprints={name:fingerprint([row.asDict() for row in spark.table(name).collect()],list(schema)) for name,schema in SCHEMAS.items()}
            response = {"database":db,"ads":[r.asDict() for r in spark.table("ads_daily").collect()],"table_names":list(SCHEMAS)+list(sqls),"dwd_row_counts":{name:value["rows"] for name,value in dwd_fingerprints.items()},"dwd_fingerprints":dwd_fingerprints}
        elif payload["action"] == "query":
            response = execute_query(spark,payload,output)
        elif payload["action"] == "query_many":
            response = {"results":[execute_query(spark,item,str(Path(output).with_name(f"query_{i}.json"))) for i,item in enumerate(payload["queries"])]}
        else: raise ValueError("Unknown Spark job action")
        Path(output).write_text(json.dumps(response,default=json_value,ensure_ascii=False),encoding="utf-8")
    except Exception as exc:
        import traceback
        traceback.print_exc()
        Path(output).write_text(json.dumps(serialize_spark_error(exc,locals().get("cancelled_job_ids",set()))),encoding="utf-8")
    finally: spark.stop()

if __name__ == "__main__":
    # Each request is a dedicated native worker. Hive may retain JVM threads even
    # after Spark.stop(); close the worker only after its response is persisted.
    code = 0
    try:
        main(sys.argv[1],sys.argv[2])
    except BaseException:
        import traceback
        traceback.print_exc()
        code = 1
    finally:
        import os,logging
        from pyspark import SparkContext
        logging.getLogger("py4j").setLevel(logging.CRITICAL)
        try:
            SparkContext._gateway.jvm.java.lang.System.exit(code)
        finally:
            os._exit(code)

