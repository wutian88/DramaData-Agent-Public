"""TTL cleanup restricted to UUID request directories, never warehouse snapshots."""
from pathlib import Path
import re,time,shutil,subprocess
_LAST={}
PATTERN=r'job_[0-9a-f]{32}'
def cleanup_stale_requests(root,max_age=86400):
    base=(Path(root)/'spark_requests').resolve()
    now=time.time()
    if now-_LAST.get(str(base),0)<300:return
    _LAST[str(base)]=now
    try:
        for p in base.iterdir() if base.exists() else []:
            try:
                if re.fullmatch(PATTERN,p.name) and p.is_dir() and p.resolve().parent==base and now-p.stat().st_mtime>max_age:
                    shutil.rmtree(p,ignore_errors=True)
            except OSError:pass
    except OSError:pass
    script="""from pathlib import Path
import re,time,shutil,os,signal
base=Path('/tmp/dramadata')
if base.exists():
 for p in base.iterdir():
  if re.fullmatch('job_[0-9a-f]{32}',p.name) and p.is_dir() and p.resolve().parent==base and time.time()-p.stat().st_mtime>86400:
   try:
    pid=int((p/'driver.pid').read_text());cmd=Path('/proc/'+str(pid)+'/cmdline').read_bytes()
    if str(p).encode() in cmd and os.getpgid(pid)==pid:os.killpg(pid,signal.SIGKILL)
   except (OSError,ValueError):pass
   shutil.rmtree(p,ignore_errors=True)
"""
    try:subprocess.run(['docker','exec','dramadata-spark','python3','-c',script],capture_output=True,timeout=20)
    except (OSError,subprocess.TimeoutExpired):pass
