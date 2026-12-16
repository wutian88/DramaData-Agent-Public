"""Independent native driver lifetime bound, including abrupt host termination."""
import os,re,sys,time,signal,shutil
from pathlib import Path

def watch(pid,seconds,remote):
    if not re.fullmatch(r'/tmp/dramadata/job_[0-9a-f]{32}',remote) or pid<=1 or seconds<=0:
        raise ValueError('Invalid watchdog target')
    def identity():
        try:
            stat=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()
            cmd=Path(f'/proc/{pid}/cmdline').read_bytes()
            return stat[19] if remote.encode() in cmd and os.getpgid(pid)==pid else None
        except (OSError,IndexError):return None
    initial=identity()
    if initial is None:return
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        if identity()!=initial:return
        time.sleep(min(1,max(0,end-time.monotonic())))
    if identity()==initial:
        try:os.killpg(pid,signal.SIGKILL)
        except ProcessLookupError:return
        # Parent is root-owned: reader can erase contents, but may leave an empty
        # directory for privileged TTL cleanup. No input/result data remains.
        shutil.rmtree(remote,ignore_errors=True)

if __name__=='__main__':watch(int(sys.argv[1]),float(sys.argv[2]),sys.argv[3])
