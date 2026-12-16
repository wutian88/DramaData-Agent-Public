import time
import pytest


def _slow(pipe):
    pipe.send({'ready':True})
    while True:
        message=pipe.recv()
        time.sleep(2)
        pipe.send(message)


def test_worker_timeout_terminates_native_work():
    from agent.knowledge.resources import BoundedWorker
    with BoundedWorker(_slow,(),memory_bytes=512*1024*1024,start_timeout=10) as w:
        started=time.monotonic()
        with pytest.raises(TimeoutError):w.call('synthetic',timeout=.1)
        assert time.monotonic()-started<2
        assert not w.process.is_alive()


def test_worker_has_explicit_finite_memory_budget():
    from agent.knowledge.resources import BoundedWorker
    with pytest.raises(ValueError):BoundedWorker(_slow,(),memory_bytes=0)
