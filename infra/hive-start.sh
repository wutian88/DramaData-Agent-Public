#!/usr/bin/env bash
set -euo pipefail
# SERVICE_OPTS contains the database password: deliberately never enable shell tracing.
export HADOOP_CLIENT_OPTS="-Xmx768m ${SERVICE_OPTS:-}"
if ! /opt/hive/bin/schematool -dbType postgres -info >/tmp/schema-info.log 2>&1; then
  /opt/hive/bin/schematool -dbType postgres -initSchema
fi
exec /opt/hive/bin/hive --service metastore
