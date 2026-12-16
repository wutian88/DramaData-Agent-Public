"""B2 & M4 differential verification: compare T1 worktree against baseline commit 00341e1."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

BASE_COMMIT = '00341e1'
WORKTREE_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = WORKTREE_ROOT / 'eval' / 'rag_dev' / 'trace_contract_v1.json'
ARTIFACTS_DIR = WORKTREE_ROOT.parent / f'{WORKTREE_ROOT.name}-artifacts'
BASE_EXPORT_DIR = ARTIFACTS_DIR / f'base_{BASE_COMMIT}'
SHARED_INDEX_DIR = ARTIFACTS_DIR / 'shared_fake_index_t1'
REPORT_PATH = ARTIFACTS_DIR / 't1_diff_report.json'

EXTERNAL_FIELDS = (
    'behavior',
    'answer',
    'rows',
    'sql',
    'metric',
    'definition',
    'definitions',
    'data_as_of',
    'plan',
    'mode',
    'citations',
    'index_id',
    'degraded',
    'rerank',
    'conflict',
    'conflict_reason',
    'conflict_metrics',
)

ADDED_CASES_SOURCE = (
    'All 30 synthetic differential cases (including the 6 newly added cases for Ruling 1: '
    'unauth_ads_pay_rate, mock_empty_chunks_dau, mock_empty_chunks_boundary, '
    'mock_target_not_retrieved, mock_retriever_timeout_error, mock_facts_missing_dau) '
    'were authored directly in eval/rag_dev/diff_t1_vs_base.py using only metrics/m1.yaml '
    'and agent/auth.py role policies; no questions_*.jsonl or holdout datasets were read.'
)

FIXED_CASES = [
    # Positive single-metric (real FakeEmbedding index)
    {'id': 'pos_dau_admin', 'mode': 'index', 'role': 'admin', 'query': '日活怎么算', 'early_exit': None},
    {'id': 'pos_new_users_content', 'mode': 'index', 'role': 'content', 'query': '新增用户口径是什么', 'early_exit': None},
    {'id': 'pos_retention_d1_null', 'mode': 'index', 'role': 'content', 'query': '次日留存率为什么会出现NULL', 'early_exit': None},
    {'id': 'pos_dau_null', 'mode': 'index', 'role': 'admin', 'query': 'dau为什么返回null', 'early_exit': None},
    {'id': 'pos_pay_rate_finance', 'mode': 'index', 'role': 'finance', 'query': '付费率定义是什么', 'early_exit': None},
    {'id': 'pos_roas_d7_ads', 'mode': 'index', 'role': 'ads', 'query': '7日ROAS口径', 'early_exit': None},
    {'id': 'pos_cpa_ads', 'mode': 'index', 'role': 'ads', 'query': '获客成本怎么算', 'early_exit': None},
    {'id': 'pos_gross_pay_finance', 'mode': 'index', 'role': 'finance', 'query': '付费总额定义', 'early_exit': None},
    {'id': 'pos_net_pay_admin', 'mode': 'index', 'role': 'admin', 'query': '净付费收入口径', 'early_exit': None},
    {'id': 'pos_play_count_admin', 'mode': 'index', 'role': 'admin', 'query': '播放量怎么算', 'early_exit': None},
    # Multi-metric
    {'id': 'multi_dau_new_users', 'mode': 'index', 'role': 'content', 'query': '日活和新增用户怎么算', 'early_exit': None},
    {'id': 'multi_cpa_roas_ads', 'mode': 'index', 'role': 'ads', 'query': 'CPA和7日ROAS口径是什么', 'early_exit': None},
    # Boundary rule
    {'id': 'boundary_module_admin', 'mode': 'index', 'role': 'admin', 'query': '知识模块能做什么', 'early_exit': None},
    {'id': 'boundary_kb_content', 'mode': 'index', 'role': 'content', 'query': '知识库规则是什么', 'early_exit': None},
    # Early-exit: no_evidence (unrelated / unresolved / ambiguous / empty retrieval)
    {'id': 'unrelated_weather', 'mode': 'index', 'role': 'admin', 'query': '今天天气怎么样', 'early_exit': 'no_evidence'},
    {'id': 'unresolved_metric', 'mode': 'index', 'role': 'admin', 'query': '未知神秘指标怎么算', 'early_exit': 'no_evidence'},
    {'id': 'ambiguous_retention', 'mode': 'index', 'role': 'admin', 'query': '留存口径怎么算', 'early_exit': 'no_evidence'},
    {'id': 'mock_empty_chunks_dau', 'mode': 'mock_empty', 'role': 'admin', 'query': '日活怎么算', 'early_exit': 'no_evidence'},
    {'id': 'mock_empty_chunks_boundary', 'mode': 'mock_empty', 'role': 'content', 'query': '知识模块能做什么', 'early_exit': 'no_evidence'},
    {'id': 'mock_target_not_retrieved', 'mode': 'mock_wrong_metric', 'role': 'admin', 'query': '日活怎么算', 'early_exit': 'no_evidence'},
    # Early-exit: unauthorized roles
    {'id': 'unauth_content_arppu', 'mode': 'index', 'role': 'content', 'query': 'arppu怎么算', 'early_exit': 'unauthorized'},
    {'id': 'unauth_ads_dau', 'mode': 'index', 'role': 'ads', 'query': '日活怎么算', 'early_exit': 'unauthorized'},
    {'id': 'unauth_content_spend', 'mode': 'index', 'role': 'content', 'query': '投流消耗口径', 'early_exit': 'unauthorized'},
    {'id': 'unauth_ads_pay_rate', 'mode': 'index', 'role': 'ads', 'query': '付费率怎么算', 'early_exit': 'unauthorized'},
    # Early-exit: fault (retriever errors / unavailable status)
    {'id': 'mock_retriever_error', 'mode': 'mock_error', 'role': 'admin', 'query': '日活怎么算', 'early_exit': 'fault'},
    {'id': 'mock_status_unavailable', 'mode': 'mock_unavailable', 'role': 'admin', 'query': '日活怎么算', 'early_exit': 'fault'},
    {'id': 'mock_retriever_timeout_error', 'mode': 'mock_timeout', 'role': 'finance', 'query': '付费率怎么算', 'early_exit': 'fault'},
    # Additional refusal edge cases: conflict, incomplete coverage, facts missing
    {'id': 'mock_conflict_dau', 'mode': 'mock_conflict', 'role': 'admin', 'query': '日活怎么算', 'early_exit': None},
    {'id': 'mock_incomplete_coverage', 'mode': 'mock_incomplete', 'role': 'admin', 'query': '日活和新增用户怎么算', 'early_exit': None},
    {'id': 'mock_facts_missing_dau', 'mode': 'mock_facts_missing', 'role': 'admin', 'query': '日活怎么算', 'early_exit': None},
]

RETRIEVE_CONTRACT_CASES = [
    {'id': 'ret_dau_admin', 'role': 'admin', 'query': '日活怎么算', 'k': 5},
    {'id': 'ret_roas_ads', 'role': 'ads', 'query': '7日ROAS口径', 'k': 5},
    {'id': 'ret_boundary_content', 'role': 'content', 'query': '知识模块能做什么', 'k': 5},
    {'id': 'ret_unrelated_finance', 'role': 'finance', 'query': '今天天气怎么样', 'k': 3},
]

_WORKER_CODE = r"""
import json
import os
from pathlib import Path
import sys

expected_root = Path(sys.argv[1]).resolve()
index_dir = Path(sys.argv[2]).resolve()
store_root = Path(sys.argv[3]).resolve()
payload = json.loads(sys.stdin.read())

import agent
import agent.knowledge.answer as _answer_mod
import agent.knowledge.service as _service_mod
agent_path = Path(agent.__file__).resolve() if getattr(agent, '__file__', None) else Path(next(iter(agent.__path__))).resolve()
answer_path = Path(_answer_mod.__file__).resolve()
service_path = Path(_service_mod.__file__).resolve()
for _label, _p in (('agent', agent_path), ('answer', answer_path), ('service', service_path)):
    try:
        _p.relative_to(expected_root)
    except ValueError:
        raise SystemExit(f'ISOLATION_ERROR: {_label} loaded from {_p}, expected under {expected_root}')

from agent.auth import Principal
from agent.knowledge.answer import explain
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.service import KnowledgeService
from agent.knowledge.store import IndexStore
from metrics.catalog import catalog

store = IndexStore(index_dir, store_root, FakeEmbedding())
if not (index_dir / 'CURRENT.json').exists():
    store.build()

def _make_chunk(metric_name, chunk_id, definition=None, facts=None):
    m = catalog[metric_name]
    if facts is None:
        facts = {
            'display_name': m['display_name'],
            'definition': definition if definition is not None else m['definition'],
            'caveats': m['caveats'],
            'query_constraints': m['query_constraints'],
            'strategy': m.get('strategy', {}),
        }
    return {
        'chunk_id': chunk_id,
        'doc_id': f'doc-{metric_name}',
        'path': 'metrics/m1.yaml',
        'paragraph': 1,
        'index_id': 'mock-idx',
        'metric': metric_name,
        'source_type': 'authoritative',
        'roles': ['admin', 'finance', 'content', 'ads'],
        'status': 'current',
        'text': 'mock prose',
        'facts': facts,
    }

explain_outputs = {}
explain_traces = {}
retrieve_outputs = {}
with KnowledgeService(store) as service:
    for case in payload['cases']:
        p = Principal(f"u-{case['role']}", case['role'])
        mode = case['mode']
        if mode == 'index':
            res = explain(case['query'], p, retriever=service.retrieve)
        elif mode == 'mock_empty':
            res = explain(case['query'], p, retriever=lambda q, pr, k: {'status': 'ok', 'chunks': [], 'index_id': 'mock-idx', 'degraded': [], 'rerank': None})
        elif mode == 'mock_wrong_metric':
            c_other = _make_chunk('new_users', 'c-other-only')
            res = explain(case['query'], p, retriever=lambda q, pr, k, _c=c_other: {'status': 'ok', 'chunks': [_c], 'index_id': 'mock-idx', 'degraded': [], 'rerank': None})
        elif mode == 'mock_conflict':
            c1 = _make_chunk('dau', 'c-dau-1')
            c2 = _make_chunk('dau', 'c-dau-2', definition='冲突定义')
            res = explain(case['query'], p, retriever=lambda q, pr, k, _c=(c1, c2): {'status': 'ok', 'chunks': list(_c), 'index_id': 'mock-idx', 'degraded': [], 'rerank': None})
        elif mode == 'mock_error':
            def _raise(q, pr, k):
                raise RuntimeError('simulated failure')
            res = explain(case['query'], p, retriever=_raise)
        elif mode == 'mock_timeout':
            def _timeout(q, pr, k):
                raise TimeoutError('simulated timeout')
            res = explain(case['query'], p, retriever=_timeout)
        elif mode == 'mock_unavailable':
            res = explain(case['query'], p, retriever=lambda q, pr, k: {'status': 'unavailable', 'chunks': [], 'index_id': 'mock-idx', 'degraded': ['dense_unavailable'], 'rerank': None})
        elif mode == 'mock_incomplete':
            c1 = _make_chunk('dau', 'c-dau-only')
            res = explain(case['query'], p, retriever=lambda q, pr, k, _c=c1: {'status': 'ok', 'chunks': [_c], 'index_id': 'mock-idx', 'degraded': [], 'rerank': None})
        elif mode == 'mock_facts_missing':
            c1 = _make_chunk('dau', 'c-dau-nofacts', facts={})
            res = explain(case['query'], p, retriever=lambda q, pr, k, _c=c1: {'status': 'ok', 'chunks': [_c], 'index_id': 'mock-idx', 'degraded': [], 'rerank': None})
        else:
            raise ValueError(f'unknown mode: {mode}')
        explain_outputs[case['id']] = {k: res.get(k) for k in payload['external_fields']}
        explain_traces[case['id']] = res.get('trace', [])

    for rcase in payload['retrieve_cases']:
        p = Principal(f"u-{rcase['role']}", rcase['role'])
        rres = service.retrieve(rcase['query'], p, rcase['k'])
        retrieve_outputs[rcase['id']] = {
            'keys': sorted(rres.keys()),
            'types': {k: type(v).__name__ for k, v in rres.items()},
            'values_no_elapsed': {k: v for k, v in rres.items() if k != 'elapsed_ms'},
        }

out = {
    'agent_file': str(agent_path),
    'answer_file': str(answer_path),
    'service_file': str(service_path),
    'explain': explain_outputs,
    'explain_traces': explain_traces,
    'retrieve': retrieve_outputs,
}
sys.stdout.write(json.dumps(out, ensure_ascii=False))
"""


def _export_base_commit(dest_dir: Path):
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ['git', 'archive', '--format=zip', BASE_COMMIT],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        check=True,
    )
    with zipfile.ZipFile(io.BytesIO(proc.stdout)) as zf:
        zf.extractall(dest_dir)


def _offline_env(pythonpath_dir: Path):
    env = os.environ.copy()
    env['PYTHONPATH'] = str(pythonpath_dir)
    env['LLM_MODE'] = 'mock'
    env['LLM_ALLOW_LIVE'] = '0'
    env['KNOWLEDGE_ALLOW_PAID'] = '0'
    env['KNOWLEDGE_ALLOW_GEMINI'] = '0'
    env['KNOWLEDGE_ALLOW_SILICONFLOW'] = '0'
    env['KNOWLEDGE_EMBEDDING'] = 'fake'
    env['PYTHONIOENCODING'] = 'utf-8'
    return env


def _run_isolated(target_root: Path, index_dir: Path, store_root: Path):
    payload = {
        'cases': FIXED_CASES,
        'retrieve_cases': RETRIEVE_CONTRACT_CASES,
        'external_fields': list(EXTERNAL_FIELDS),
    }
    env = _offline_env(target_root)
    proc = subprocess.run(
        [sys.executable, '-c', _WORKER_CODE, str(target_root), str(index_dir), str(store_root)],
        cwd=str(target_root),
        env=env,
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        encoding='utf-8',
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f'Subprocess failed for {target_root} (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}'
        )
    return json.loads(proc.stdout)


def _validate_diag_step(case, t1_trace, contract):
    violations = []
    step_name = contract['trace_step_name']
    req = contract['required_fields']
    diag_steps = [s for s in t1_trace if isinstance(s, dict) and s.get('step') == step_name]
    if len(diag_steps) != 1:
        violations.append(f'expected 1 {step_name} step, found {len(diag_steps)}')
        return violations
    diag = diag_steps[0]
    for field, spec in req.items():
        if field not in diag:
            violations.append(f'missing field {field}')
            continue
        val = diag[field]
        expected_type = spec['type']
        if expected_type == 'str' and not isinstance(val, str):
            violations.append(f'{field} expected str, got {type(val).__name__}')
        elif expected_type == 'list[str]' and not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
            violations.append(f'{field} expected list[str]')
        elif expected_type == 'list[dict]' and not (isinstance(val, list) and all(isinstance(x, dict) for x in val)):
            violations.append(f'{field} expected list[dict]')
    if diag.get('reason_code') not in req['reason_code']['enum']:
        violations.append(f"invalid reason_code {diag.get('reason_code')!r}")
    allowed_keys = set(req['retrieved_chunks']['allowed_item_keys'])
    forbidden_keys = set(req['retrieved_chunks']['forbidden_item_keys'])
    for idx, item in enumerate(diag.get('retrieved_chunks', [])):
        if not isinstance(item, dict):
            violations.append(f'retrieved_chunks[{idx}] not dict')
            continue
        keys = set(item.keys())
        if not (keys <= allowed_keys):
            violations.append(f'retrieved_chunks[{idx}] disallowed keys: {sorted(keys - allowed_keys)}')
        if keys & forbidden_keys:
            violations.append(f'retrieved_chunks[{idx}] forbidden keys: {sorted(keys & forbidden_keys)}')
    if case.get('early_exit') == 'unauthorized':
        if diag.get('requested_metrics') != []:
            violations.append(f"unauthorized case must have requested_metrics==[], got {diag.get('requested_metrics')}")
        if diag.get('reason_code') != 'METRIC_UNAUTHORIZED':
            violations.append(f"unauthorized case expected METRIC_UNAUTHORIZED, got {diag.get('reason_code')}")
    return violations


def main():
    contract = json.loads(CONTRACT_PATH.read_text(encoding='utf-8'))
    step_name = contract['trace_step_name']

    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    _export_base_commit(BASE_EXPORT_DIR)
    if SHARED_INDEX_DIR.exists():
        shutil.rmtree(SHARED_INDEX_DIR)
    SHARED_INDEX_DIR.mkdir(parents=True, exist_ok=True)

    base_res = _run_isolated(BASE_EXPORT_DIR, SHARED_INDEX_DIR, BASE_EXPORT_DIR)
    t1_res = _run_isolated(WORKTREE_ROOT, SHARED_INDEX_DIR, BASE_EXPORT_DIR)

    diffs = []
    trace_non_diag_diffs = []
    diag_contract_issues = []
    early_exit_counts = {'unauthorized': 0, 'no_evidence': 0, 'fault': 0}

    for case in FIXED_CASES:
        cid = case['id']
        cat = case.get('early_exit')
        if cat in early_exit_counts:
            early_exit_counts[cat] += 1

        b_out = base_res['explain'][cid]
        t_out = t1_res['explain'][cid]
        if b_out != t_out:
            field_diffs = {
                f: {'base': b_out.get(f), 't1': t_out.get(f)}
                for f in EXTERNAL_FIELDS
                if b_out.get(f) != t_out.get(f)
            }
            diffs.append({'case_id': cid, 'field_diffs': field_diffs})

        b_trace = base_res['explain_traces'][cid]
        t_trace = t1_res['explain_traces'][cid]
        t_non_diag = [s for s in t_trace if not (isinstance(s, dict) and s.get('step') == step_name)]
        if t_non_diag != b_trace:
            trace_non_diag_diffs.append({'case_id': cid, 'base_trace': b_trace, 't1_non_diag_trace': t_non_diag})

        v = _validate_diag_step(case, t_trace, contract)
        if v:
            diag_contract_issues.append({'case_id': cid, 'violations': v})

    retrieve_diffs = []
    for rcase in RETRIEVE_CONTRACT_CASES:
        rid = rcase['id']
        b_ret = base_res['retrieve'][rid]
        t_ret = t1_res['retrieve'][rid]
        if b_ret != t_ret:
            retrieve_diffs.append({'case_id': rid, 'base': b_ret, 't1': t_ret})

    report = {
        'base_commit': BASE_COMMIT,
        'base_agent_file': base_res['agent_file'],
        't1_agent_file': t1_res['agent_file'],
        'total_cases': len(FIXED_CASES),
        'early_exit_counts': early_exit_counts,
        'added_cases_source': ADDED_CASES_SOURCE,
        'diff_count': len(diffs),
        'diffs': diffs,
        'trace_non_diag_diff_count': len(trace_non_diag_diffs),
        'trace_non_diag_diffs': trace_non_diag_diffs,
        'diag_contract_violations': len(diag_contract_issues),
        'diag_contract_issues': diag_contract_issues,
        'retrieve_contract_cases': len(RETRIEVE_CONTRACT_CASES),
        'retrieve_contract_equal': len(retrieve_diffs) == 0,
        'retrieve_diffs': retrieve_diffs,
    }
    REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps({
        'report_path': str(REPORT_PATH),
        'base_agent_file': report['base_agent_file'],
        't1_agent_file': report['t1_agent_file'],
        'total_cases': report['total_cases'],
        'early_exit_counts': report['early_exit_counts'],
        'diff_count': report['diff_count'],
        'trace_non_diag_diff_count': report['trace_non_diag_diff_count'],
        'diag_contract_violations': report['diag_contract_violations'],
        'retrieve_contract_equal': report['retrieve_contract_equal'],
    }, indent=2, ensure_ascii=False))
    if (
        report['diff_count'] != 0
        or report['trace_non_diag_diff_count'] != 0
        or report['diag_contract_violations'] != 0
        or not report['retrieve_contract_equal']
        or any(count < 2 for count in early_exit_counts.values())
    ):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
