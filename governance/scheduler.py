"""Small dependency-aware, fail-fast DAG with bounded per-task retries."""
from dataclasses import dataclass, field
from typing import Callable
from governance.alerts import alert

@dataclass
class Task:
    name: str
    run: Callable
    dependencies: tuple = field(default_factory=tuple)
    retries: int = 1


def run_dag(tasks, root):
    pending = {t.name:t for t in tasks}
    if len(pending) != len(tasks): raise ValueError("Duplicate DAG task")
    done = {}
    while pending:
        ready = [t for t in pending.values() if all(d in done for d in t.dependencies)]
        if not ready: raise ValueError("DAG cycle or missing dependency")
        for task in ready:
            for attempt in range(task.retries+1):
                try:
                    done[task.name] = task.run(); break
                except Exception as exc:
                    if attempt == task.retries:
                        alert(f"Task {task.name} failed after {attempt+1} attempts: {exc}", root); raise
            del pending[task.name]
    return done
