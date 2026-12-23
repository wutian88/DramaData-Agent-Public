"""Immutable warehouse versions and a transactional publication registry.

Local DuckDB is for offline tests. storage=hdfs always submits a Spark job;
there is deliberately no fallback to local execution.
"""
from __future__ import annotations
import json
import os
import sqlite3
import threading
import uuid
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from contextlib import contextmanager,closing
import copy
from pathlib import Path

from governance.alerts import alert
from governance.quality import evaluate, evaluate_warnings, reconcile
from metrics.catalog import metric_table_dependencies
from simulator.generate import generate_raw
from warehouse.clean import SCHEMAS, clean
from warehouse.transforms import statements
from governance.quality import evaluate, reconcile
from governance.alerts import alert

_LOCKS = {}; _LOCKS_GUARD = threading.Lock()
_DUCK_POOL = {}
_DUCK_POOL_LOCK = threading.Lock()
_DUCK_POOL_MAX_IDLE = 4


def _checkout_duckdb(path: str):
    import duckdb
    with _DUCK_POOL_LOCK:
        bucket = _DUCK_POOL.get(path)
        if bucket:
            con = bucket.pop()
            if not bucket:
                del _DUCK_POOL[path]
            return con
    return duckdb.connect(path, read_only=True, config={"enable_external_access": False})


def _checkin_duckdb(path: str, con, *, broken: bool = False):
    if broken:
        try:
            con.close()
        except Exception:
            pass
        return
    evict = []
    with _DUCK_POOL_LOCK:
        bucket = _DUCK_POOL.setdefault(path, [])
        if len(bucket) < _DUCK_POOL_MAX_IDLE:
            bucket.append(con)
        else:
            evict.append(con)
        while len(_DUCK_POOL) > 8:
            oldest = next((k for k in _DUCK_POOL if k != path), None)
            if oldest is None:
                break
            evict.extend(_DUCK_POOL.pop(oldest, []))
    for old_con in evict:
        try:
            old_con.close()
        except Exception:
            pass


def json_value(v):
    if isinstance(v, (date, datetime)): return v.isoformat()
    if isinstance(v, Decimal): return float(v)
    return v


class Warehouse:
    def __init__(self, root: Path, storage: str = "local", lookback_days: int = 3):
        if storage not in ("local", "hdfs"): raise ValueError("storage must be local or hdfs")
        self.root = Path(root).resolve(); self.root.mkdir(parents=True, exist_ok=True)
        self.storage = storage; self.lookback_days = lookback_days
        if lookback_days < 0: raise ValueError("lookback_days must be nonnegative")
        with _LOCKS_GUARD:
            self._build_lock = _LOCKS.setdefault(str(self.root), threading.Lock())
        self._init_registry()

    @contextmanager
    def _connect_registry(self):
        # sqlite Connection.__exit__ commits/rolls back; it does not close handles.
        with closing(sqlite3.connect(self.root/"registry.sqlite", timeout=30)) as con:
            con.row_factory = sqlite3.Row
            with con:
                yield con

    def _init_registry(self):
        with self._connect_registry() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE IF NOT EXISTS snapshots (version TEXT PRIMARY KEY,batch_id TEXT,storage TEXT,path TEXT,data_as_of TEXT,status TEXT,created_at TEXT,report TEXT)")
            con.execute("CREATE TABLE IF NOT EXISTS active_snapshot (storage TEXT PRIMARY KEY, version TEXT)")
            con.execute('CREATE TABLE IF NOT EXISTS publish_registry (table_name TEXT,dt TEXT,batch_id TEXT,status TEXT,published_at TEXT,version TEXT,PRIMARY KEY(table_name,dt,version))')
            con.execute("CREATE TABLE IF NOT EXISTS quality_results (version TEXT,rule TEXT,passed INTEGER,observed TEXT)")
            con.execute("CREATE TABLE IF NOT EXISTS partition_stats (version TEXT,table_name TEXT,dt TEXT,row_count INTEGER,null_keys INTEGER,duplicates INTEGER,PRIMARY KEY(version,table_name,dt))")

    def _snapshot(self):
        if hasattr(self, "_pinned_snapshot"):
            return self._pinned_snapshot
        with self._connect_registry() as con:
            row = con.execute("SELECT s.* FROM snapshots s JOIN active_snapshot a ON s.version=a.version WHERE a.storage=?", (self.storage,)).fetchone()
            return dict(row) if row else None

    @contextmanager
    def read_snapshot(self):
        snapshot = self._snapshot()
        if snapshot is None: raise ValueError("No published snapshot")
        pinned = copy.copy(self)
        pinned._pinned_snapshot = snapshot
        yield pinned

    def current_batch(self):
        snapshot = self._snapshot(); return snapshot["batch_id"] if snapshot else None

    def status(self):
        snapshot = self._snapshot()
        return {"batch_id":snapshot["batch_id"] if snapshot else None, "data_as_of":snapshot["data_as_of"] if snapshot else None, "storage":self.storage, "version":snapshot["version"] if snapshot else None}

    def build(self, profile="smoke", batch_id=None, raw=None, fail_quality=False):
        with self._build_lock:
            return self._build(profile, batch_id, raw, fail_quality)

    def _build(self, profile, batch_id, raw, fail_quality):
        raw = generate_raw(profile=profile) if raw is None else raw
        version = "v"+uuid.uuid4().hex
        batch_id = batch_id or version
        if not isinstance(batch_id, str) or len(batch_id)>200: raise ValueError("Invalid batch_id")
        tables, cleaning = clean(raw)
        data_as_of = max([r["dt"] for t, rows in tables.items() if t != "dwd_users" for r in rows] or [r["install_date"] for r in tables["dwd_users"]] or [""])
        if not data_as_of: raise ValueError("quality: empty batch")
        result = {"batch_id":batch_id,"version":version,"storage":self.storage,"data_as_of":data_as_of,"lookback_days":self.lookback_days,"rebuild_mode":"full_snapshot","quality":cleaning}
        snapshots = self.root/"snapshots"; snapshots.mkdir(exist_ok=True)
        if self.storage == "local":
            path, ads, table_names = self._build_local(raw,tables,version,data_as_of)
        else:
            from warehouse.spark_backend import build_spark
            try:
                path, ads, table_names = build_spark(self.root,raw,tables,version,data_as_of)
            except ValueError as exc:
                if not str(exc).startswith('quality:'): raise
                # A pre-publication equivalence failure is still an auditable failed build.
                check={'rule':'spark_python_dwd_multiset_equivalence','passed':False,'observed':str(exc)}
                result['status']='failed'; result['quality']['checks']=[check]
                now=datetime.now(timezone.utc).isoformat()
                with self._connect_registry() as con:
                    con.execute('INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?)',
                        (version,batch_id,self.storage,'snapshot_'+version,data_as_of,'failed',now,json.dumps(result)))
                    con.execute('INSERT INTO quality_results VALUES (?,?,?,?)',
                        (version,check['rule'],0,json.dumps(check['observed'])))
                (self.root/'last_build.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
                alert(f'Warehouse equivalence gate failed for {batch_id}; active snapshot unchanged',self.root)
                raise
        checks = evaluate(tables)
        if self.storage=='hdfs':
            checks.append({'rule':'spark_python_dwd_multiset_equivalence','passed':True,'observed':'all staged DWD fields and duplicate multiplicities matched before publication'})
        if fail_quality: checks.append({"rule":"injected_failure","passed":False,"observed":1})
        accounting = reconcile(tables,ads)
        checks.append({"rule":"layer_reconciliation","passed":accounting["passed"],"observed":accounting["difference_cents"]})
        warnings = evaluate_warnings(tables, cleaning)
        result["quality"]["checks"] = checks; result["quality"]["warnings"] = warnings; result["reconciliation"] = accounting
        passed = all(c["passed"] for c in checks)
        if passed and self.storage == "hdfs":
            from warehouse.spark_backend import publish_spark
            publish_spark(path)
        now = datetime.now(timezone.utc).isoformat()
        result["status"] = "published" if passed else "failed"
        # Single transaction changes all table/partition statuses and the snapshot pointer.
        # Immutable versions are retained, so a reader holding an old version can finish.
        with self._connect_registry() as con:
            con.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?)", (version,batch_id,self.storage,str(path),data_as_of,result["status"],now,json.dumps(result)))
            con.executemany("INSERT INTO quality_results VALUES (?,?,?,?)", [(version,c["rule"],int(c["passed"]),json.dumps(c["observed"])) for c in checks])
            dates = sorted({r["dt"] for t,rows in tables.items() if t != "dwd_users" for r in rows})
            con.executemany("INSERT INTO publish_registry VALUES (?,?,?,?,?,?)", [(t,dt,batch_id,result["status"],now if passed else None,version) for t in table_names for dt in dates])
            table_rules = cleaning.get("table_rules") or {}
            p_rows = []
            for t in table_names:
                col = "install_date" if t == "dwd_users" else "dt"
                by_dt = {}
                for r in tables.get(t, []):
                    d = r.get(col)
                    if d:
                        by_dt[d] = by_dt.get(d, 0) + 1
                all_dts = sorted(set(dates) | set(by_dt))
                t_nulls = int((table_rules.get(t) or {}).get("null_key", 0))
                t_dups = int((table_rules.get(t) or {}).get("deduplicated", 0))
                for d in all_dts:
                    p_rows.append((version, t, d, by_dt.get(d, 0), t_nulls, t_dups))
            con.executemany("INSERT INTO partition_stats VALUES (?,?,?,?,?,?)", p_rows)
            if passed:
                con.execute("INSERT INTO active_snapshot VALUES (?,?) ON CONFLICT(storage) DO UPDATE SET version=excluded.version", (self.storage,version))
        (self.root/"last_build.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
        if passed and warnings:
            alert(f"Warehouse quality warnings for {batch_id}: " + ", ".join(w["rule"] for w in warnings), self.root)
        if not passed:
            alert(f"Warehouse quality gate failed for {batch_id}; active snapshot unchanged",self.root)
            raise ValueError("quality gate failed: "+", ".join(c["rule"] for c in checks if not c["passed"]))
        return result

    def _build_local(self,raw,tables,version,data_as_of):
        import duckdb
        ods_dir = self.root/"ods"/version; ods_dir.mkdir(parents=True)
        ods = duckdb.connect(str(ods_dir/"ods.duckdb"))
        # ODS preserves unfiltered raw records, including duplicates and rejected rows.
        for name,rows in raw.items():
            if not rows: continue
            source = ods_dir/(name+".json")
            source.write_text(json.dumps(rows,ensure_ascii=False),encoding="utf-8")
            escaped = str(source).replace("'", "''")
            ods.execute(f"CREATE TABLE ods_{name} AS SELECT * FROM read_json_auto('{escaped}',format='array')")
            destination = str((ods_dir/name).resolve()).replace("'", "''")
            if "dt" in rows[0]:
                ods.execute(f"COPY ods_{name} TO '{destination}' (FORMAT PARQUET, PARTITION_BY(dt))")
            source.unlink()
        ods.close()
        path = self.root/"snapshots"/(version+".duckdb")
        con = duckdb.connect(str(path))
        try:
            for name,schema in SCHEMAS.items():
                con.execute(f"CREATE TABLE {name} ("+", ".join(f"{k} {t}" for k,t in schema.items())+")")
                if tables[name]:
                    con.executemany(f"INSERT INTO {name} VALUES ("+",".join("?" for _ in schema)+")", [tuple(r[k] for k in schema) for r in tables[name]])
            sqls = statements(data_as_of=data_as_of)
            for name,sql in sqls.items(): con.execute(f"CREATE TABLE {name} AS {sql}")
            cursor = con.execute("SELECT * FROM ads_daily")
            columns = [c[0] for c in cursor.description]
            ads = [dict(zip(columns,row)) for row in cursor.fetchall()]
            con.execute("CHECKPOINT")
        finally: con.close()
        return path,ads,list(SCHEMAS)+list(sqls)

    def query(self, sql: str, timeout: float = 10, max_rows: int = 100, max_bytes: int = 1000000, guarded: bool = False, deadline_seconds: float | None = None):
        overall_deadline = time.monotonic()+deadline_seconds if deadline_seconds is not None else None
        if deadline_seconds is not None:
            timeout = min(timeout,deadline_seconds)
        deadline = time.monotonic()+timeout
        if timeout <= 0 or max_rows < 1 or max_bytes < 1: raise ValueError("Query limits must be positive")
        snapshot = self._snapshot()
        if not snapshot: raise ValueError("No published snapshot")
        # Defense in depth: this connection only opens one immutable published DB.
        import sqlglot
        from sqlglot import exp
        parsed = sqlglot.parse(sql,read="spark")
        if len(parsed)!=1 or not isinstance(parsed[0],exp.Query): raise ValueError("Read-only SELECT required")
        allowed = set(SCHEMAS) | set(statements())
        ctes = {node.alias_or_name.lower() for node in parsed[0].find_all(exp.CTE)}
        for table in parsed[0].find_all(exp.Table):
            if table.db.lower() == "information_schema" and table.name.lower() == "tables" and snapshot["storage"] == "local":
                continue
            if table.db or table.catalog or table.name.lower() not in allowed | ctes:
                raise ValueError("Query references a table outside the published snapshot")
        if parsed[0].find(exp.Into): raise ValueError("Read-only SELECT required")
        if snapshot["storage"] == "hdfs":
            from warehouse.spark_backend import query_spark
            remaining = overall_deadline-time.monotonic() if overall_deadline is not None else None
            if remaining is not None and remaining<=0: raise TimeoutError("Whole query deadline exceeded")
            return query_spark(self.root,snapshot["path"],sql,timeout,max_rows,max_bytes,guarded=guarded,deadline_seconds=remaining)
        con = _checkout_duckdb(snapshot["path"])
        broken = False
        expired = threading.Event()
        def cancel_query():
            expired.set()
            con.interrupt()
        timer = threading.Timer(max(0,deadline-time.monotonic()),cancel_query); timer.daemon=True
        try:
            translated = parsed[0].sql(dialect="duckdb")
            if time.monotonic() >= deadline: raise TimeoutError("Query timeout exceeded")
            timer.start()
            cursor = con.execute(translated)
            columns = [c[0] for c in cursor.description]
            fetched = cursor.fetchmany(max_rows+1)
            if expired.is_set() or time.monotonic() >= deadline: raise TimeoutError("Query timeout exceeded")
            if len(fetched)>max_rows: raise ValueError("Result row limit exceeded")
            rows = [{k:json_value(v) for k,v in zip(columns,r)} for r in fetched]
            if len(json.dumps(rows,ensure_ascii=False).encode())>max_bytes: raise ValueError("Result byte limit exceeded")
            return rows
        except Exception:
            broken = True
            raise
        finally:
            timer.cancel()
            if timer.ident is not None: timer.join(timeout=1)
            _checkin_duckdb(snapshot["path"], con, broken=broken or expired.is_set() or timer.is_alive())

    def query_many(self,queries,timeout=30,max_rows=10000000,max_bytes=2000000000,guarded=False):
        """Batch trusted diagnostics pinned to one published version."""
        with self.read_snapshot() as view:
            if self.storage == "hdfs":
                from warehouse.spark_backend import query_many_spark
                return query_many_spark(self.root,view._snapshot()["path"],queries,timeout,max_rows,max_bytes,guarded)
            return [view.query(sql,timeout,max_rows,max_bytes,guarded) for sql in queries]

    def last_report(self):
        snapshot = self._snapshot()
        if not snapshot: raise ValueError("No published snapshot")
        return json.loads(snapshot["report"])

    def inspect_freshness_and_quality(self, metric_id, start, end, *, expected_as_of=None):
        """Inspect batch completion, per-table freshness, partition continuity, and quality warnings on pinned snapshot."""
        snapshot = self._snapshot()
        if not snapshot:
            return {"status": "quality_failed", "reason": "no_published_snapshot", "stale_tables": {}, "missing_partitions": {}, "failed_rules": ["no_published_snapshot"], "latest_build_failed": False, "quality_warnings": []}
        version = snapshot["version"]
        deps = metric_table_dependencies(metric_id)
        dep_tables = [t for t, _ in deps]
        report = json.loads(snapshot["report"]) if snapshot.get("report") else {}
        with self._connect_registry() as con:
            failed_rows = con.execute("SELECT rule FROM quality_results WHERE version=? AND passed=0", (version,)).fetchall()
            failed_rules = [r["rule"] for r in failed_rows]
            newer_failed = con.execute(
                "SELECT 1 FROM snapshots WHERE storage=? AND created_at > ? AND status='failed' LIMIT 1",
                (self.storage, snapshot["created_at"]),
            ).fetchone()
            latest_build_failed = bool(newer_failed)
            if snapshot.get("status") != "published" or failed_rules:
                return {"status": "quality_failed", "reason": "quality_check_failed", "stale_tables": {}, "missing_partitions": {}, "failed_rules": failed_rules or [snapshot.get("status", "failed")], "latest_build_failed": latest_build_failed, "quality_warnings": []}
            p_rows = con.execute(
                "SELECT table_name, dt, row_count FROM partition_stats WHERE version=?",
                (version,),
            ).fetchall()
            reg_rows = con.execute(
                "SELECT table_name, dt, status FROM publish_registry WHERE version=?",
                (version,),
            ).fetchall()

        stats_by_table = {}
        for r in p_rows:
            stats_by_table.setdefault(r["table_name"], {})[r["dt"]] = int(r["row_count"])
        reg_by_table = {}
        for r in reg_rows:
            reg_by_table.setdefault(r["table_name"], {})[r["dt"]] = r["status"]

        has_reg = bool(reg_by_table)
        has_stats = bool(stats_by_table)
        all_reg_dts = [d for tr in reg_by_table.values() for d, st in tr.items() if st == "published"]
        all_stat_dts = [d for t, ts in stats_by_table.items() if t != "dwd_users" for d in ts]
        batch_min_dt = min(all_reg_dts) if all_reg_dts else (min(all_stat_dts) if all_stat_dts else None)
        if (not has_reg and not has_stats) or batch_min_dt is None:
            return {
                "status": "quality_failed",
                "reason": "metadata_missing",
                "stale_tables": {},
                "missing_partitions": {},
                "failed_rules": ["missing_snapshot_metadata"],
                "latest_build_failed": latest_build_failed,
                "quality_warnings": [],
            }

        from datetime import timedelta
        s_date = date.fromisoformat(start)
        e_date = date.fromisoformat(end)
        window_days = [(s_date + timedelta(days=i)).isoformat() for i in range((e_date - s_date).days + 1)]
        has_pre_batch_dates = any(d < batch_min_dt for d in window_days)
        target_end = max(end, expected_as_of) if expected_as_of else end

        stale_tables = {}
        missing_partitions = {}
        missing_metadata = []
        for table in dep_tables:
            t_stats = stats_by_table.get(table)
            t_reg = reg_by_table.get(table, {})
            published_dts = [d for d, st in t_reg.items() if st == "published"]
            if published_dts:
                table_max_dt = max(published_dts)
                if table_max_dt < target_end:
                    stale_tables[table] = table_max_dt
                for d in window_days:
                    if batch_min_dt <= d <= table_max_dt and (t_reg.get(d) != "published" or (t_stats is not None and d not in t_stats)):
                        missing_partitions.setdefault(table, []).append(d)
            elif not has_reg and t_stats is not None:
                table_max_dt = max(t_stats) if t_stats else ""
                if not table_max_dt or table_max_dt < target_end:
                    stale_tables[table] = table_max_dt or "none"
                for d in window_days:
                    if batch_min_dt <= d <= table_max_dt and d not in t_stats:
                        missing_partitions.setdefault(table, []).append(d)
            else:
                missing_metadata.append(f"missing_publish_metadata:{table}")

        if missing_metadata:
            return {
                "status": "quality_failed",
                "reason": "metadata_missing",
                "stale_tables": stale_tables,
                "missing_partitions": missing_partitions,
                "failed_rules": missing_metadata,
                "latest_build_failed": latest_build_failed,
                "quality_warnings": [],
            }

        raw_warnings = (report.get("quality") or {}).get("warnings") or []
        warnings = [w for w in raw_warnings if not w.get("table") or w["table"] in dep_tables]
        if latest_build_failed:
            warnings.append({"rule": "latest_build_failed", "observed": 1})

        if missing_partitions:
            status = "missing_partition"
        elif stale_tables:
            status = "delayed"
        else:
            status = "ok"

        return {
            "status": status,
            "stale_tables": stale_tables,
            "missing_partitions": missing_partitions,
            "failed_rules": [],
            "latest_build_failed": latest_build_failed,
            "quality_warnings": warnings,
            "has_pre_batch_dates": has_pre_batch_dates,
        }

