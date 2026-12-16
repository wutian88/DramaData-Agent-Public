"""Killable knowledge validation worker; limits do not constrain the warehouse process."""
import math
import multiprocessing
import os


def _memory_limit(amount):
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes as w
        size=ctypes.c_size_t
        class Basic(ctypes.Structure):
            _fields_=[('process_time',ctypes.c_longlong),('job_time',ctypes.c_longlong),
                      ('flags',w.DWORD),('min_ws',size),('max_ws',size),('active',w.DWORD),
                      ('affinity',size),('priority',w.DWORD),('scheduling',w.DWORD)]
        class IO(ctypes.Structure):
            _fields_=[(name,ctypes.c_ulonglong) for name in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]
        class Extended(ctypes.Structure):
            _fields_=[('basic',Basic),('io',IO),('process_memory',size),('job_memory',size),('peak_process',size),('peak_job',size)]
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.CreateJobObjectW.restype=w.HANDLE
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,w.LPCWSTR]
        kernel.SetInformationJobObject.argtypes=[w.HANDLE,ctypes.c_int,ctypes.c_void_p,w.DWORD]
        kernel.AssignProcessToJobObject.argtypes=[w.HANDLE,w.HANDLE]
        kernel.GetCurrentProcess.restype=w.HANDLE
        job=kernel.CreateJobObjectW(None,None)
        info=Extended();info.basic.flags=0x100;info.process_memory=amount
        if not job or not kernel.SetInformationJobObject(job,9,ctypes.byref(info),ctypes.sizeof(info)) or not kernel.AssignProcessToJobObject(job,kernel.GetCurrentProcess()):
            raise OSError('cannot enforce embedding worker memory limit')
        return job  # Keep the handle live for the worker lifetime.
    import resource
    resource.setrlimit(resource.RLIMIT_AS,(amount,amount))
    return None


def _entry(pipe,target,args,memory_bytes):
    import faulthandler
    faulthandler.enable()
    # Native vector math needs one thread in this bounded single-query worker.
    for name in ('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS'):
        os.environ[name]='1'
    try:
        handle=_memory_limit(memory_bytes)
        target(pipe,*args)
    except BaseException as exc:
        try:pipe.send({'worker_error':type(exc).__name__})
        except (OSError,EOFError):pass
    finally:pipe.close()


class BoundedWorker:
    def __init__(self,target,args,memory_bytes=256*1024**2,start_timeout=120):
        if not isinstance(memory_bytes,int) or not 128*1024**2<=memory_bytes<=8*1024**3:
            raise ValueError('invalid embedding worker memory budget')
        context=multiprocessing.get_context('spawn')
        self.pipe,child=context.Pipe()
        self.process=context.Process(target=_entry,args=(child,target,args,memory_bytes),daemon=True)
        self.process.start();child.close()
        try:
            ready=self._receive(start_timeout)
            if ready!={'ready':True}:raise RuntimeError('offline worker initialization failed')
        except BaseException:
            self.close();raise

    def _receive(self,timeout):
        if not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or timeout<=0:
            raise ValueError('invalid worker deadline')
        if not self.pipe.poll(timeout):
            self.close();raise TimeoutError('offline embedding deadline exceeded; worker terminated')
        try:message=self.pipe.recv()
        except (EOFError,OSError):
            self.process.join(1);code=self.process.exitcode
            self.close();raise RuntimeError(f'offline embedding worker unavailable; exit={code}') from None
        if isinstance(message,dict) and 'worker_error' in message:
            self.close()
            if message['worker_error']=='ValueError':raise ValueError('knowledge worker integrity or input failure')
            raise RuntimeError('knowledge worker failed: '+message['worker_error'])
        return message

    def call(self,message,timeout):
        if not self.process.is_alive():raise RuntimeError('offline embedding worker stopped')
        self.pipe.send(message)
        return self._receive(timeout)

    def close(self):
        if self.process.is_alive():
            self.process.terminate();self.process.join(2)
            if self.process.is_alive():self.process.kill();self.process.join(2)
        self.pipe.close()

    def __enter__(self):return self
    def __exit__(self,*args):self.close()
