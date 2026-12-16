"""pytest release hook: audit owned multiprocessing workers after fixture teardown."""
import json
import multiprocessing
import os
from pathlib import Path
import time


def audit_workers():
    children=[dict(pid=p.pid,name=p.name,alive=p.is_alive())
              for p in multiprocessing.active_children() if p.is_alive()]
    return dict(timestamp=time.time(),owned_spawn_workers=len(children),children=children,
        scope='pytest-owned multiprocessing children, including bounded source/Qdrant workers')


def pytest_sessionfinish(session,exitstatus):
    report=audit_workers()
    target=Path(os.environ.get('VERIFY_WORKER_AUDIT','data/task_d2/worker_audit.json'))
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_text(json.dumps(report,indent=2),encoding='utf8')
    print('\nWORKER_AUDIT '+json.dumps(report,sort_keys=True),flush=True)
    if report['owned_spawn_workers']:
        session.exitstatus=1
