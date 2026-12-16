"""Production DWD Spark SQL: type validation, deterministic dedup, FK checks."""
from warehouse.clean import SCHEMAS, SOURCES, KEYS


def dwd_sql(table,ods):
    schema = SCHEMAS[table]
    columns = []
    conditions = []
    for col,typ in schema.items():
        expr = "o.user_id" if table == "dwd_refunds" and col == "user_id" else f"s.{col}"
        cast = f"TRY_CAST({expr} AS {'STRING' if typ == 'VARCHAR' else typ})"
        columns.append(f"{cast} AS {col}")
        conditions.append(f"{cast} IS NOT NULL")
        if typ == "BIGINT":
            conditions.append(f"{cast} >= 0")
            conditions.append(f"NOT ({expr} RLIKE '[^0-9]')")
            conditions.append(f"TRY_CAST({expr} AS DOUBLE) = {cast}")
    if "dt" in schema: conditions.extend(["TRY_CAST(s.dt AS DATE) IS NOT NULL","s.dt RLIKE '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'","LENGTH(s.dt)=10","SUBSTR(s.dt,1,4)>='0001'"])
    if "install_date" in schema: conditions.extend(["TRY_CAST(s.install_date AS DATE) IS NOT NULL","s.install_date RLIKE '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'","LENGTH(s.install_date)=10","SUBSTR(s.install_date,1,4)>='0001'"])
    joins = ""
    if table != "dwd_users" and "user_id" in schema and table != "dwd_refunds":
        joins += " JOIN dwd_users u ON CAST(s.user_id AS STRING)=u.user_id"
    if table == "dwd_orders":
        conditions += ["s.status IN ('paid','refunded','failed')", "SUBSTR(s.pay_time,1,10)=s.dt"]
    if table == "dwd_refunds":
        joins += " JOIN dwd_orders o ON CAST(s.order_id AS STRING)=o.order_id"
        conditions += ["o.status IN ('paid','refunded')", "SUBSTR(s.refund_time,1,10)=s.dt"]
    if table == "dwd_activity": conditions.append("s.event_type IN ('play','complete','unlock')")
    keys = ",".join(f"s.{k}" for k in KEYS[table])
    selected = ",".join(schema)
    return f"SELECT {selected} FROM (SELECT {','.join(columns)},ROW_NUMBER() OVER (PARTITION BY {keys} ORDER BY s._ingest_seq) AS _rn FROM {ods}.{SOURCES[table]} s{joins} WHERE {' AND '.join(conditions)}) c WHERE _rn=1"
