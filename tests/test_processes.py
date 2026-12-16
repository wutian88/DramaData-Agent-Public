import os
import subprocess
import sys,time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

def test_deadline_terminates_own_process():
    from scripts.processes import run_bounded
    started=time.monotonic()
    assert run_bounded([sys.executable,'-c','import time;time.sleep(10)'],timeout=0.2)==124
    assert time.monotonic()-started<4


@pytest.mark.parametrize('failure', ['nonzero', 'os_error', 'timeout'])
def test_windows_tree_fallback_warns_and_kills_owned_handle(monkeypatch, capsys, failure):
    from scripts import processes

    kernel = SimpleNamespace(TerminateJobObject=Mock(return_value=False))
    child = SimpleNamespace(pid=123, kill=Mock())
    taskkill = Mock(return_value=SimpleNamespace(returncode=1))
    if failure == 'os_error':
        taskkill.side_effect = OSError('taskkill unavailable')
    elif failure == 'timeout':
        taskkill.side_effect = subprocess.TimeoutExpired('taskkill', 2)
    monkeypatch.setattr(processes.subprocess, 'run', taskkill)

    processes._terminate_windows_tree(child, kernel, 456)

    kernel.TerminateJobObject.assert_called_once_with(456, 1)
    assert taskkill.call_args.args[0] == ['taskkill', '/PID', '123', '/T', '/F']
    assert taskkill.call_args.kwargs['timeout'] == 2
    child.kill.assert_called_once_with()
    assert 'WARNING: Windows process tree cleanup failed; terminating owned process handle' in capsys.readouterr().out


@pytest.mark.parametrize('job', [None, 456])
def test_windows_attach_order_preserves_flags_and_closes_job(monkeypatch, capsys, job):
    from scripts import processes

    order = []
    child = SimpleNamespace(pid=123, kill=Mock())
    kernel = SimpleNamespace(TerminateJobObject=Mock(return_value=True), CloseHandle=Mock())

    def wait(timeout):
        order.append(('wait', timeout))
        if timeout == .2:
            raise subprocess.TimeoutExpired('owned command', timeout)
        return 0

    child.wait = wait

    def popen(args, **kwargs):
        order.append('popen')
        assert kwargs['creationflags'] == 0x08000200
        return child

    def attach(got):
        assert got is child
        order.append('attach')
        return kernel, job

    monkeypatch.setattr(processes, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(processes.subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200, raising=False)
    monkeypatch.setattr(processes.subprocess, 'Popen', popen)
    monkeypatch.setattr(processes, '_attach_windows_job', attach)
    monkeypatch.setattr(processes.subprocess, 'run', Mock(return_value=SimpleNamespace(returncode=1)))

    assert processes.run_bounded(['owned command'], .2, creationflags=0x08000000) == 124
    assert order == ['popen', 'attach', ('wait', .2), ('wait', 10)]
    if job:
        kernel.CloseHandle.assert_called_once_with(job)
        child.kill.assert_not_called()
    else:
        kernel.CloseHandle.assert_not_called()
        child.kill.assert_called_once_with()
        assert 'WARNING: Windows process tree cleanup failed' in capsys.readouterr().out


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object integration')
def test_windows_job_terminates_descendant_created_after_attachment(tmp_path, monkeypatch):
    """Real owned process tree; deliberately does not claim to close the pre-attach race."""
    import ctypes
    from ctypes import wintypes
    from scripts import processes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    release = tmp_path / 'attached'
    pid_file = tmp_path / 'descendant.pid'
    descendant = None
    parent = None
    original_attach = processes._attach_windows_job
    script = '''import pathlib, subprocess, sys, time
release, pid_file = map(pathlib.Path, sys.argv[1:])
end = time.monotonic() + 5
while not release.exists():
    if time.monotonic() > end: sys.exit(1)
    time.sleep(.01)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
pending = pid_file.with_suffix('.tmp')
pending.write_text(str(child.pid))
pending.replace(pid_file)
time.sleep(30)
'''

    def attach_and_observe(child):
        nonlocal descendant, parent
        parent = child
        attached_kernel, job = original_attach(child)
        if not job:
            pytest.skip('Host does not permit assigning the owned child to a Job')
        try:
            release.write_text('attached')
            end = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < end:
                time.sleep(.01)
            assert pid_file.exists(), 'owned child did not create descendant'
            # Keep the process handle open, avoiding PID reuse ambiguity.
            descendant = kernel.OpenProcess(0x00100000 | 0x0001, False, int(pid_file.read_text()))
            assert descendant, 'could not observe owned descendant'
            return attached_kernel, job
        except BaseException:
            attached_kernel.TerminateJobObject(job, 1)
            attached_kernel.CloseHandle(job)
            raise

    monkeypatch.setattr(processes, '_attach_windows_job', attach_and_observe)
    try:
        assert processes.run_bounded([sys.executable, '-c', script, str(release), str(pid_file)], .2) == 124
        assert parent.poll() is not None
        assert kernel.WaitForSingleObject(descendant, 2000) == 0, 'owned descendant survived Job termination'
    finally:
        if parent is not None and parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        if descendant:
            if kernel.WaitForSingleObject(descendant, 0) != 0:
                kernel.TerminateProcess(descendant, 1)
                kernel.WaitForSingleObject(descendant, 2000)
            kernel.CloseHandle(descendant)
