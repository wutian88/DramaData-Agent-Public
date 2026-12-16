"""Bound external commands and terminate only their own process tree on deadline."""
import os
import signal
import subprocess


def _attach_windows_job(child):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    job = kernel.CreateJobObjectW(None, None)
    if job:
        if kernel.AssignProcessToJobObject(job, int(child._handle)):
            return kernel, job
        kernel.CloseHandle(job)
    return kernel, None


def _terminate_windows_tree(child, kernel, job):
    if job and kernel.TerminateJobObject(job, 1):
        return

    # Some hosts block nested jobs, while restricted shells can block taskkill.
    try:
        result = subprocess.run(
            ['taskkill', '/PID', str(child.pid), '/T', '/F'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
        )
        if result.returncode == 0:
            return
    except (OSError, subprocess.TimeoutExpired):
        pass

    print('WARNING: Windows process tree cleanup failed; terminating owned process handle', flush=True)
    child.kill()


def run_bounded(args, timeout, **kwargs):
    windows = os.name == 'nt'
    if windows:
        kwargs['creationflags'] = kwargs.get('creationflags', 0) | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs['start_new_session'] = True
    child = subprocess.Popen(args, **kwargs)
    # Bind immediately; post-creation assignment still has an early-descendant race.
    kernel, job = _attach_windows_job(child) if windows else (None, None)
    try:
        return child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f'TIMEOUT: terminating owned process tree PID={child.pid}', flush=True)
        if windows:
            _terminate_windows_tree(child, kernel, job)
        else:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait(timeout=10)
        return 124
    finally:
        if job:
            kernel.CloseHandle(job)
