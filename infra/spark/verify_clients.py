from pyspark.sql import SparkSession
import sys,json
spark=(SparkSession.builder.master("local[1]").appName("OfflineBundledHiveClientVerification")
.config("spark.ui.enabled","false")
.config("spark.sql.hive.metastore.version","3.1.3")
.config("spark.sql.hive.metastore.jars","path")
.config("spark.sql.hive.metastore.jars.path","file:///opt/hive-client-jars/*.jar")
.config("spark.sql.warehouse.dir","file:///tmp/bundled-hive-probe/warehouse")
.config("spark.hadoop.javax.jdo.option.ConnectionURL","jdbc:derby:;databaseName=/tmp/bundled-hive-probe/metastore_db;create=true")
.enableHiveSupport().getOrCreate())
exit_code=1
try:
 print("BUNDLED_HIVE_NATIVE_PROOF "+json.dumps({"python":sys.version.split()[0],"spark":spark.version,"hive_metastore_client":"3.1.3","java":spark.sparkContext._jvm.java.lang.System.getProperty("java.version"),"network":"disabled","databases":[r.asDict() for r in spark.sql("SHOW DATABASES").collect()]}))
 exit_code=0
finally:
 try:
  spark.stop()
 except Exception:
  exit_code=1
 # Hive3 embedded metastore owns background JVM threads. End this preparation
 # JVM explicitly only after recording the real SQL outcome and stopping Spark.
 import os,logging
 logging.getLogger("py4j").setLevel(logging.CRITICAL)
 try:
  spark.sparkContext._jvm.java.lang.System.exit(exit_code)
 finally:
  os._exit(exit_code)
