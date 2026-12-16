#!/usr/bin/env bash
set -euo pipefail
export HADOOP_CONF_DIR=/config
/opt/hadoop/bin/hdfs dfsadmin -safemode wait
/opt/hadoop/bin/hdfs dfs -mkdir -p /tmp
/opt/hadoop/bin/hdfs dfs -chmod 1777 /tmp
/opt/hadoop/bin/hdfs dfs -mkdir -p /warehouse/ods /warehouse/snapshots
/opt/hadoop/bin/hdfs dfs -chown warehouse:writers /warehouse /warehouse/ods
/opt/hadoop/bin/hdfs dfs -chown root:writers /warehouse/snapshots
/opt/hadoop/bin/hdfs dfs -chmod 771 /warehouse
/opt/hadoop/bin/hdfs dfs -chmod 700 /warehouse/ods
/opt/hadoop/bin/hdfs dfs -chmod 1771 /warehouse/snapshots
