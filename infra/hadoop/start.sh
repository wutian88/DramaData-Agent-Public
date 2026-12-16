#!/usr/bin/env bash
set -euo pipefail
export HADOOP_CONF_DIR=/config
if [ "$1" = namenode ]; then
  mkdir -p /hadoop/dfs/name
  if [ ! -f /hadoop/dfs/name/current/VERSION ]; then
    /opt/hadoop/bin/hdfs namenode -format -clusterid dramadata -nonInteractive
  fi
  exec /opt/hadoop/bin/hdfs namenode
else
  mkdir -p /hadoop/dfs/data
  exec /opt/hadoop/bin/hdfs datanode
fi
