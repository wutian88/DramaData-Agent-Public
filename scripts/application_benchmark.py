"""Synthetic in-process /ask and pooled session read benchmarks for verify_application."""
from collections import Counter
import os
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from tempfile import TemporaryDirectory
from time import perf_counter


def measure(label, workers, count, operation):
    def timed(_):
        start = perf_counter()
        status = operation()
        return status, 1000 * (perf_counter() - start)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        start = perf_counter()
        rows = list(pool.map(timed, range(count)))
        elapsed = perf_counter() - start
    statuses = Counter(status for status, _ in rows)
    times = sorted(ms for status, ms in rows if status == 200)
    if not times or set(statuses) - {200, 429}:
        raise RuntimeError(f'{label} unexpected statuses {statuses}')
    p50, p95 = (round(times[ceil(p * len(times)) - 1], 2) for p in (0.50, 0.95))
    print(label, workers, dict(statuses), 'success p50/p95 ms', p50, p95,
          'success/s', round(len(times) / elapsed, 2), flush=True)


def run(dsn):
    from fastapi.testclient import TestClient
    from agent.api import create_app
    from agent.application_state import PgApplicationState
    from warehouse.engine import Warehouse

    state = PgApplicationState(dsn)
    try:
        with TemporaryDirectory() as root:
            warehouse = Warehouse(root, storage='local')
            warehouse.build(profile='smoke', batch_id='load-smoke')
            app = create_app(root=root, warehouse=warehouse, application_state=state, routing_enabled=True)
            with TestClient(app) as client:
                def send(question):
                    return client.post('/ask', headers={'Authorization': 'Bearer demo-content'},
                                       json={'question': question})

                seed = send('日活')
                seed.raise_for_status()
                sid = seed.json()['session_id']

                def lookup():
                    return 200 if state.get_session(sid) else 404

                def ask(question, route):
                    result = send(question)
                    if result.status_code == 200 and result.json().get('route') != route:
                        raise RuntimeError('Unexpected route')
                    return result.status_code

                for n in (1, 4, 8):
                    measure('pg-session', n, 200, lookup)
                for group in ((1, 4, 8), (4, 8, 1), (8, 1, 4)):
                    for n in group:
                        measure('ask-clarify', n, 48, lambda: ask('日活', 'clarify'))
                for n in (1, 8):
                    measure('ask-workflow', n, 12, lambda: ask('2026-01-01 日活', 'workflow'))
                if ask('2026-01-01 日活', 'workflow') != 200:
                    raise RuntimeError('Capacity failed to recover')
                print('pool', state._pool.get_stats(), flush=True)

            # Hold the workload, pool and warehouse constant and alternate queue settings.
            for wait_ms in (0, 50, 50, 0):
                with patch.dict(os.environ, QUERY_QUEUE_WAIT_MS=str(wait_ms)):
                    app = create_app(root=root, warehouse=warehouse, application_state=state, routing_enabled=True)
                    with TestClient(app) as client:
                        def workflow():
                            response = client.post('/ask', headers={'Authorization': 'Bearer demo-content'},
                                                   json={'question': '2026-01-01 日活'})
                            if response.status_code == 200:
                                data = response.json()
                                if data.get('route') != 'workflow' or data.get('behavior') != 'answer':
                                    raise RuntimeError('Unexpected workflow response')
                            return response.status_code

                        if workflow() != 200:
                            raise RuntimeError('Warmup failed')
                        measure(f'queue-{wait_ms}ms', 8, 64, workflow)
                        if workflow() != 200:
                            raise RuntimeError('Capacity failed to recover')
    finally:
        state.close()
