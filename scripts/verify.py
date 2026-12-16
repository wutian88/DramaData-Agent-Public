"""Fail-closed release gate: local test success never replaces HDFS integration."""
import argparse
import os
import json
from pathlib import Path
import subprocess
import sys
import time
from scripts.processes import run_bounded
from scripts.provenance import source_snapshot
ROOT = Path(__file__).resolve().parents[1]
M20_PREFLIGHT_STEP = "M2.0 offline protocol preflight, zero model requests"
steps = [
 ("HDFS infrastructure", [sys.executable,"-m","scripts.infra","up"], 600),
 ("HDFS warehouse pipeline", [sys.executable,"-m","warehouse.runner","pipeline","--profile","smoke","--storage","hdfs"], 600),
 ("HDFS reconciliation", [sys.executable,"-m","warehouse.runner","reconcile","--storage","hdfs"], 180),
 ("HDFS publication API and runtime integration", [sys.executable,"-m","scripts.hdfs_checks"], 3660),
 ("HDFS Mock Agent 40-question A/B/C evaluation", [sys.executable,"-m","eval.run_eval","--mode","mock","--split","all","--storage","hdfs","--output-dir","data/task_d/hdfs_eval"], 3600),
 ("publication API regression", [sys.executable,"-m","pytest","tests/test_api.py","-v"], 180),
 ("metrics independent oracle", [sys.executable,"-m","metrics.check"], 180),
 (M20_PREFLIGHT_STEP, [sys.executable,"-m","eval.m20","--dry-run","--output","data/task_d/verify_preflight","--storage","hdfs"], 90),
 # The full offline suite took 682 seconds on Ubuntu WSL 2, including worker tests.
 # Allow bounded headroom for the suite without changing individual query deadlines.
 ("all tests incl SQL attacks and permissions", [sys.executable,"-m","pytest","-q","--durations=30","-p","scripts.worker_audit"], 1200),
 ("Synthetic knowledge dev regression, fake embeddings, NOT real RAG quality", [sys.executable,"-m","scripts.knowledge","verify","--output","data/task_d/verify_knowledge.json"], 180),
 ("Local Mock engineering evaluation, NOT real model quality", [sys.executable,"-m","eval.run_eval","--mode","mock","--split","all","--storage","local","--output-dir","data/task_d/local_eval"], 300),
]
def steps_for(v4_args=None, *, m20_protocol_receipt=None):
    selected = steps.copy()
    if m20_protocol_receipt is not None:
        selected = [
            (name, [*command, "--protocol-receipt", str(m20_protocol_receipt)], timeout)
            if name == M20_PREFLIGHT_STEP else (name, command, timeout)
            for name, command, timeout in selected
        ]
    return selected


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--m20-protocol-receipt", type=Path, help="Path to the M2.0 protocol receipt JSON")
    config = parser.parse_args(argv)
    return run_steps(steps_for(None, m20_protocol_receipt=config.m20_protocol_receipt))


def run_steps(selected):
    failed = []
    print("DramaData Agent verify | M1 foundation + offline evaluation controls", flush=True)
    provenance = source_snapshot(ROOT)
    print('SOURCE_START '+json.dumps(provenance,sort_keys=True),flush=True)
    for name, command, timeout in selected:
        print("\n=== " + name + " ===\n$ " + subprocess.list2cmdline(command), flush=True)
        started = time.monotonic()
        try:
            env=dict(os.environ, PYTHONIOENCODING="utf-8", LLM_MODE="mock", KNOWLEDGE_ALLOW_PAID="0", KNOWLEDGE_ALLOW_GEMINI="0", KNOWLEDGE_ALLOW_SILICONFLOW="0", VERIFY_WORKER_AUDIT="data/task_d2/worker_audit.json", RUN_HDFS_INTEGRATION="0", RUN_HDFS_TESTS="0", ALLOW_DEMO_AUTH="1")
            if name == M20_PREFLIGHT_STEP:
                env.pop("M20_PROTOCOL_RECEIPT", None)
            if name == M20_PREFLIGHT_STEP and "--protocol-receipt" not in command:
                print("Missing M2.0 protocol receipt. Provide --m20-protocol-receipt to scripts.verify.", flush=True)
                code = 2
            else:
                code = run_bounded(command,cwd=ROOT,env=env,timeout=timeout)
        except subprocess.TimeoutExpired:
            code = 124
            print("TIMEOUT",flush=True)
        print(f"RESULT exit={code} elapsed={time.monotonic()-started:.2f}s",flush=True)
        if code:
            failed.append(name)
        if code and name == "HDFS infrastructure":
            print("HDFS unavailable. Dependent HDFS pipeline/reconcile will still run and report failures.",flush=True)
    final_provenance = source_snapshot(ROOT)
    print('SOURCE_END '+json.dumps(final_provenance,sort_keys=True),flush=True)
    if provenance['files']!=final_provenance['files'] or provenance['git_commit']!=final_provenance['git_commit']:
        failed.append('source changed during verification')
    if failed:
        print("\nFAILED: " + "; ".join(failed), flush=True)
        print("M1 NOT ACCEPTED. M2 remains gated. No substitute local OK.",flush=True)
        return 1
    print("\nOK: mandatory M1 foundation and offline controls passed; real-model and M2 feature acceptance are separate",flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
