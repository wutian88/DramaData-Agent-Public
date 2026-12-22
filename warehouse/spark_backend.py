"""Docker Spark submission transport. Never executes DuckDB for HDFS requests."""
from __future__ import annotations
import json
import subprocess
import uuid
import time
import shutil
import os
from pathlib import Path

CONTAINER = "dramadata-spark"


class SparkQueryError(RuntimeError):
    def __init__(self,response):
        super().__init__(response["error"])
        self.cancelled_job_ids = response.get("cancelled_job_ids",[])
        self.exception_type = response.get("exception_type")
        self.exception_module = response.get("exception_module")
        self.error_class = response.get("error_class")


def _hdfs(args,user="warehouse",check=True):
    command = ["docker","exec","--env",f"HADOOP_USER_NAME={user}","dramadata-namenode","/opt/hadoop/bin/hdfs","dfs"]+args
    result = subprocess.run(command,capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=120)
    if check and result.returncode:
        raise RuntimeError("HDFS access command failed: "+result.stderr)
    return result


def publish_spark(database):
    # No reader access is granted to a failed staging version.
    version = database.removeprefix("snapshot_")
    if not version.startswith("v") or not version[1:].isalnum(): raise ValueError("Invalid snapshot version")
    target = f"/warehouse/snapshots/{version}"
    # The privileged publication controller seals the version after quality succeeds.
    # Writer and reader Spark workers cannot mutate any already published version.
    _hdfs(["-chgrp","-R","readers",target],user="root")
    # X grants traverse only to directories, never executable bits to Parquet files.
    _hdfs(["-chmod","-R","a-w,g+rX,o-rwx",target],user="root")
    _hdfs(["-chown","-R","root:readers",target],user="root")



def _run(args, timeout=180, log_file=None):
    try:
        if log_file is not None:
            with Path(log_file).open("w",encoding="utf-8") as log:
                result = subprocess.run(args,stdout=log,stderr=subprocess.STDOUT,text=True,encoding="utf-8",errors="replace",timeout=timeout)
            output = Path(log_file).read_text(encoding="utf-8",errors="replace")
        else:
            result = subprocess.run(args,capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=timeout)
            output = result.stdout+result.stderr
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"HDFS/Spark query timeout: {exc}") from exc
    except OSError as exc:
        raise RuntimeError(f"HDFS/Spark unavailable: {exc}") from exc
    if result.returncode:
        raise RuntimeError("HDFS/Spark command failed: "+output[-6000:])
    return output


def _request(root,payload,timeout=300,deadline_seconds=None):
    deadline = time.monotonic()+deadline_seconds if deadline_seconds is not None else None
    def step(args,timeout,log_file=None):
        if deadline is not None:
            timeout = min(timeout,deadline-time.monotonic())
            if timeout<=0: raise TimeoutError("Whole query deadline exceeded")
        return _run(args,timeout=timeout,log_file=log_file)
    from warehouse.maintenance import cleanup_stale_requests
    cleanup_stale_requests(root)
    task = "job_"+uuid.uuid4().hex
    work = Path(root)/"spark_requests"/task; work.mkdir(parents=True)
    request = work/"request.json"; result = work/"response.json"
    request.write_text(json.dumps(payload,ensure_ascii=False),encoding="utf-8")
    remote = "/tmp/dramadata/"+task
    try:
        step(["docker","exec",CONTAINER,"mkdir","-p",remote],timeout=20)
        step(["docker","exec",CONTAINER,"chmod","700",remote],timeout=20)
        step(["docker","cp",str(request),CONTAINER+":"+remote+"/request.json"],timeout=60)
        user = "warehouse" if payload["action"] == "build" else "reader"
        step(["docker","exec",CONTAINER,"chown","-R",f"{user}:{user}",remote],timeout=20)
        # Record the native session leader, so transport timeout also kills the Spark driver.
        launcher = "import os,sys,subprocess\nfrom pathlib import Path\ntry:\n os.setsid()\nexcept PermissionError:\n if os.getpgrp()!=os.getpid():raise\nPath(sys.argv[1]).write_text(str(os.getpid()))\nsubprocess.Popen(['python3','/app/warehouse/worker_watchdog.py',str(os.getpid()),sys.argv[4],str(Path(sys.argv[1]).parent)],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\nos.execv('/opt/spark/bin/spark-submit',['spark-submit','/app/warehouse/spark_job.py',sys.argv[2],sys.argv[3]])"
        try:
            step(["docker","exec","--user",user,"--env",f"HOME=/home/{user}","--env",f"HADOOP_USER_NAME={user}",CONTAINER,"python3","-c",launcher,remote+"/driver.pid",remote+"/request.json",remote+"/response.json",str(timeout+30)],timeout=timeout,log_file=work/"spark.log")
        except BaseException:
            killer = "import os,sys,signal;from pathlib import Path;p=Path(sys.argv[1]);pid=int(p.read_text()) if p.exists() else None;os.killpg(pid,signal.SIGKILL) if pid else None"
            try:
                subprocess.run(["docker","exec",CONTAINER,"python3","-c",killer,remote+"/driver.pid"],capture_output=True,timeout=15)
            except (OSError,subprocess.TimeoutExpired):pass
            raise
        step(["docker","cp",CONTAINER+":"+remote+"/response.json",str(result)],timeout=30)
        response = json.loads(result.read_text(encoding="utf-8"))
        if "error" in response: raise SparkQueryError(response)
        return response
    finally:
        # All paths are generated locally from a UUID, never supplied by SQL or users.
        cleanup="import shutil,sys;shutil.rmtree(sys.argv[1],ignore_errors=True)"
        try:
            subprocess.run(['docker','exec',CONTAINER,'python3','-c',cleanup,remote],capture_output=True,timeout=20)
        except (OSError,subprocess.TimeoutExpired):
            pass  # Cleanup must never replace the original query outcome.
        if os.getenv("DRAMA_KEEP_SPARK_DIAGNOSTICS")!="1":
            shutil.rmtree(work,ignore_errors=True)
        else:
            request.unlink(missing_ok=True)



def build_spark(root,raw,tables,version,data_as_of):
    from warehouse.wire import normalize_raw
    payload = {"action":"build","raw":normalize_raw(raw),"version":version,"data_as_of":data_as_of}
    try:
        result = _request(root,payload,timeout=900)
    except SparkQueryError as exc:
        if exc.exception_type=='ValueError' and exc.exception_module=='builtins' and str(exc).startswith('quality:'):
            raise ValueError(str(exc)) from exc
        raise
    if result["dwd_row_counts"] != {name:len(rows) for name,rows in tables.items()}:
        raise ValueError("quality: Spark DWD row counts differ from independent normalization")
    from warehouse.equivalence import fingerprint
    from warehouse.clean import SCHEMAS
    expected={name:fingerprint(rows,list(SCHEMAS[name])) for name,rows in tables.items()}
    if result.get('dwd_fingerprints')!=expected:
        raise ValueError('quality: Spark/Python DWD row multiset differs')
    return result["database"],result["ads"],result["table_names"]


def query_spark(root,database,sql,timeout,max_rows,max_bytes,guarded=False,deadline_seconds=None):
    result = _request(root,{"action":"query","database":database,"sql":sql,"timeout":timeout,"max_rows":max_rows,"max_bytes":max_bytes,"guarded":guarded},timeout=max(180,timeout+120),deadline_seconds=deadline_seconds)
    return result["rows"]


def query_many_spark(root,database,queries,timeout=30,max_rows=10000000,max_bytes=2000000000,guarded=False):
    """Trusted batch diagnostics: isolated reader sessions share only a SparkContext."""
    payload = {"action":"query_many","queries":[{"database":database,"sql":sql,"timeout":timeout,"max_rows":max_rows,"max_bytes":max_bytes,"guarded":guarded} for sql in queries]}
    response = _request(root,payload,timeout=max(180,len(queries)*timeout+120))
    for result in response["results"]:
        if "error" in result: raise SparkQueryError(result)
    return [r["rows"] for r in response["results"]]
