"""Explicit ODS scalar wire contract shared at ingestion, not cleaning decisions.

None stays NULL. Integral floats become canonical decimal integers; other scalars
use their textual representation. BIGINT and ISO-date acceptance remain separately
implemented in Python clean() and Spark SQL, then checked by the DWD gate.
"""
def normalize_raw(raw):
    def scalar(value):
        if value is None:return None
        if isinstance(value,float) and value.is_integer():return str(int(value))
        return str(value)
    return {name:[{k:scalar(v) for k,v in row.items()} for row in rows] for name,rows in raw.items()}
