import json
from types import SimpleNamespace
import pytest
from warehouse import spark_backend as module
@pytest.mark.parametrize('interrupt',[False,True])
def test_request_cleanup_on_success_and_keyboard_interrupt(tmp_path,monkeypatch,interrupt):
    from warehouse import maintenance
    monkeypatch.delenv('DRAMA_KEEP_SPARK_DIAGNOSTICS',raising=False)
    monkeypatch.setattr(maintenance,'cleanup_stale_requests',lambda root:None)
    commands=[]
    monkeypatch.setattr(module.subprocess,'run',lambda args,**kwargs:commands.append(args) or SimpleNamespace(returncode=0))
    def run(args,**kwargs):
        if '/app/warehouse/spark_job.py' in ' '.join(args) and interrupt:raise KeyboardInterrupt()
        if args[:2]==['docker','cp'] and 'response.json' in args[-1] and not args[-1].startswith('dramadata-spark:'):
            from pathlib import Path
            Path(args[-1]).write_text(json.dumps({'rows':[]}))
        return ''
    monkeypatch.setattr(module,'_run',run)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):module._request(tmp_path,{'action':'query'})
        assert any('os.killpg' in ' '.join(c) for c in commands)
    else:assert module._request(tmp_path,{'action':'query'})=={'rows':[]}
    assert not list((tmp_path/'spark_requests').glob('job_*'))

def test_stale_cleanup_preserves_fresh_and_unrelated_paths(tmp_path,monkeypatch):
    import os,time
    from warehouse import maintenance
    base=tmp_path/'spark_requests';base.mkdir()
    stale=base/('job_'+'0'*32);stale.mkdir()
    fresh=base/('job_'+'1'*32);fresh.mkdir()
    personal=base/'notes';personal.mkdir()
    os.utime(stale,(time.time()-90000,time.time()-90000))
    monkeypatch.setattr(maintenance.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0))
    maintenance.cleanup_stale_requests(tmp_path)
    assert not stale.exists() and fresh.exists() and personal.exists()

def test_watchdog_rejects_paths_outside_request_directory():
    from warehouse.worker_watchdog import watch
    with pytest.raises(ValueError):watch(100,1,'/warehouse/snapshots/anything')
    with pytest.raises(ValueError):watch(1,1,'/tmp/dramadata/job_'+'0'*32)
