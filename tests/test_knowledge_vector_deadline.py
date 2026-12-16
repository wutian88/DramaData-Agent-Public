import time
import pytest


def _noncooperative_vector(pipe,*args):
    pipe.send({'ready':True})
    while True:
        pipe.recv()
        time.sleep(2)
        pipe.send([])


def test_vector_worker_hard_deadline_terminates_native_work(tmp_path):
    from agent.knowledge.vector import BoundedQdrantVectors
    vector=BoundedQdrantVectors(tmp_path,tmp_path,128,worker_target=_noncooperative_vector)
    try:
        started=time.monotonic()
        with pytest.raises(TimeoutError):vector.search([0.0]*128,'admin',5,timeout=.05)
        assert time.monotonic()-started<.5
        assert not vector.worker.process.is_alive()
    finally:vector.close()
