"""Explicit HDFS test entry; never silently skips or changes to local storage."""
from pathlib import Path
import os,sys
from scripts.processes import run_bounded
root=Path(__file__).resolve().parents[1]
env=dict(os.environ,RUN_HDFS_INTEGRATION='1',RUN_HDFS_TESTS='1',LLM_MODE='mock',PYTHONIOENCODING='utf-8',ALLOW_DEMO_AUTH='1')
code=run_bounded([sys.executable,'-m','pytest','tests/test_hdfs_integration.py','tests/test_warehouse_hdfs.py','tests/test_hdfs_result_limits.py','tests/test_m11_hdfs.py','tests/test_p1_hdfs.py','-s','-v'],cwd=root,env=env,timeout=3600)
raise SystemExit(code)
