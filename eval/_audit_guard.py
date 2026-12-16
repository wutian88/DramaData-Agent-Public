"""Runtime sys.addaudithook guard, pytest plugin, and static scanner for holdout isolation.

No dependency on eval.rag_dev; safe to import directly as `eval._audit_guard`.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading

LEGACY_FORBIDDEN_PATTERNS = (
    re.compile(r'eval/dataset/holdout', re.IGNORECASE),
    re.compile(r'(?<!dev_)holdout\.jsonl', re.IGNORECASE),
    re.compile(r'eval/protocols/m20_v1\.json', re.IGNORECASE),
    re.compile(r'm20_v1\.json', re.IGNORECASE),
    re.compile(r'protocol_manifest', re.IGNORECASE),
)

DEV_HOLDOUT_SUBSTRINGS = (
    'eval/rag_dev/questions_dev_holdout.jsonl',
    'questions_dev_holdout.jsonl',
)

SCAN_FORBIDDEN_PATTERNS = (
    ('eval/dataset/holdout', re.compile(r'eval/dataset/holdout', re.IGNORECASE)),
    ('(?<!dev_)holdout\\.jsonl', re.compile(r'(?<!dev_)holdout\.jsonl', re.IGNORECASE)),
    ('protocol_manifest', re.compile(r'protocol_manifest', re.IGNORECASE)),
    ('eval.sealed', re.compile(r'eval\.sealed', re.IGNORECASE)),
    ('eval.m20', re.compile(r'eval\.m20', re.IGNORECASE)),
)

SCAN_FORBIDDEN_IMPORT_TOKENS = (
    'eval.sealed',
    'eval.m20',
    'holdout',
    'protocol_manifest',
    'm20_v1',
)

_AUDITED_PATH_EVENTS = frozenset({
    'open',
    'os.listdir',
    'os.scandir',
    'os.walk',
    'glob.glob',
    'shutil.copyfile',
    'shutil.copymode',
    'shutil.copystat',
    'shutil.copy',
    'shutil.copy2',
    'shutil.move',
})

_LOCK = threading.Lock()
_INSTALLED = False
_ACTIVE = False
_STATE = {
    'legacy_holdout_audit_hits': 0,
    'legacy_blocked_events': [],
    'dev_holdout_audit_hits': 0,
    'dev_holdout_blocked_events': [],
    'dev_holdout_allowed_opens': 0,
    'dev_holdout_access_log': [],
}


def _normalize_path_arg(arg) -> str | None:
    if isinstance(arg, str):
        raw = arg
    elif isinstance(arg, bytes):
        raw = arg.decode('utf-8', errors='replace')
    elif isinstance(arg, os.PathLike):
        raw = os.fspath(arg)
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='replace')
    else:
        return None
    return raw.replace('\\', '/').casefold()


def _extract_paths(event: str, args: tuple) -> list[str]:
    if event in ('open', 'os.listdir', 'os.scandir', 'os.walk', 'glob.glob'):
        p = _normalize_path_arg(args[0]) if args else None
        return [p] if p else []
    paths: list[str] = []
    for item in args[:2]:
        p = _normalize_path_arg(item)
        if p:
            paths.append(p)
    return paths


def _audit_hook(event: str, args: tuple) -> None:
    if not _ACTIVE or event not in _AUDITED_PATH_EVENTS:
        return
    for norm_path in _extract_paths(event, args):
        if any(rx.search(norm_path) for rx in LEGACY_FORBIDDEN_PATTERNS):
            with _LOCK:
                _STATE['legacy_holdout_audit_hits'] += 1
                _STATE['legacy_blocked_events'].append({'event': event, 'path': norm_path})
            raise PermissionError(f'AuditGuard blocked forbidden legacy path ({event}): {norm_path}')
        if any(tok in norm_path for tok in DEV_HOLDOUT_SUBSTRINGS):
            if os.environ.get('RAG_DEV_ALLOW_HOLDOUT_SUMMARY') == '1':
                with _LOCK:
                    _STATE['dev_holdout_allowed_opens'] += 1
                    _STATE['dev_holdout_access_log'].append({
                        'event': event,
                        'path': norm_path,
                        'argv': list(sys.argv),
                    })
                return
            with _LOCK:
                _STATE['dev_holdout_audit_hits'] += 1
                _STATE['dev_holdout_blocked_events'].append({'event': event, 'path': norm_path})
            raise PermissionError(f'AuditGuard blocked unauthorized dev_holdout access ({event}): {norm_path}')


def install_audit_hook() -> bool:
    global _INSTALLED, _ACTIVE
    with _LOCK:
        if not _INSTALLED:
            sys.addaudithook(_audit_hook)
            _INSTALLED = True
        _ACTIVE = True
        return _INSTALLED and _ACTIVE


def deactivate_audit_hook() -> None:
    global _ACTIVE
    with _LOCK:
        _ACTIVE = False


def get_audit_report() -> dict:
    with _LOCK:
        return {
            'installed': _INSTALLED,
            'legacy_holdout_audit_hits': _STATE['legacy_holdout_audit_hits'],
            'legacy_blocked_events': list(_STATE['legacy_blocked_events']),
            'dev_holdout_audit_hits': _STATE['dev_holdout_audit_hits'],
            'dev_holdout_blocked_events': list(_STATE['dev_holdout_blocked_events']),
            'dev_holdout_allowed_opens': _STATE['dev_holdout_allowed_opens'],
            'dev_holdout_access_log': list(_STATE['dev_holdout_access_log']),
        }


def pytest_configure(config) -> None:
    install_audit_hook()


def pytest_sessionfinish(session, exitstatus) -> None:
    report_path = os.environ.get('RAG_AUDIT_REPORT_PATH')
    if report_path:
        Path(report_path).parent.mkdir(parents=True, exist_ok=True)
        Path(report_path).write_text(json.dumps(get_audit_report(), ensure_ascii=False, indent=2), encoding='utf-8')


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    terminalreporter.write_line('AUDIT_GUARD_SUMMARY: ' + json.dumps(get_audit_report(), ensure_ascii=False, sort_keys=True))


def _iter_python_files(targets: list[str], root: Path) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in targets:
        p = Path(raw)
        if not p.is_absolute():
            p = (root / p).resolve()
        else:
            p = p.resolve()
        if p.is_dir():
            for child in sorted(p.rglob('*.py')):
                if '__pycache__' in child.parts:
                    continue
                if child not in seen:
                    seen.add(child)
                    files.append(child)
        elif p.is_file():
            if p not in seen:
                seen.add(p)
                files.append(p)
        else:
            raise FileNotFoundError(f'Scan target does not exist: {raw}')
    return files


def _resolve_local_module(module_name: str, root: Path) -> Path | None:
    parts = [part for part in module_name.split('.') if part]
    if not parts:
        return None
    candidate_file = root.joinpath(*parts).with_suffix('.py')
    if candidate_file.is_file():
        return candidate_file.resolve()
    candidate_pkg = root.joinpath(*parts, '__init__.py')
    if candidate_pkg.is_file():
        return candidate_pkg.resolve()
    return None


def _extract_imports(path: Path, root: Path) -> tuple[list[tuple[int, str]], list[Path]]:
    text = path.read_text(encoding='utf-8', errors='replace')
    imports: list[tuple[int, str]] = []
    local_deps: list[Path] = []
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return imports, local_deps
    rel = path.relative_to(root) if path.is_relative_to(root) else None
    pkg_parts = list(rel.parts[:-1]) if rel else []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
                resolved = _resolve_local_module(alias.name, root)
                if resolved:
                    local_deps.append(resolved)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            if node.level > 0 and pkg_parts is not None:
                base = pkg_parts[:max(0, len(pkg_parts) - (node.level - 1))]
                full_mod = '.'.join([*base, mod]) if mod else '.'.join(base)
            else:
                full_mod = mod
            if full_mod:
                imports.append((node.lineno, full_mod))
                resolved = _resolve_local_module(full_mod, root)
                if resolved:
                    local_deps.append(resolved)
            for alias in node.names:
                if alias.name == '*':
                    continue
                sub_mod = f'{full_mod}.{alias.name}' if full_mod else alias.name
                imports.append((node.lineno, sub_mod))
                resolved = _resolve_local_module(sub_mod, root)
                if resolved:
                    local_deps.append(resolved)
    return imports, local_deps


_DEFAULT_GUARD_HASH_FILE = Path(os.getenv('AUDIT_GUARD_SHA256_FILE', 'artifacts/audit_guard_sha256.txt'))


def _compute_file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def _resolve_expected_guard_sha256(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit.strip().split()[0].upper()
    env_val = os.environ.get('AUDIT_GUARD_EXPECTED_SHA256')
    if env_val:
        return env_val.strip().split()[0].upper()
    if _DEFAULT_GUARD_HASH_FILE.is_file():
        raw = _DEFAULT_GUARD_HASH_FILE.read_text(encoding='utf-8').strip()
        if raw:
            return raw.split()[0].upper()
    return None


def scan_targets(targets: list[str], root: Path | None = None, expected_guard_sha256: str | None = None) -> dict:
    repo_root = (root or Path(__file__).resolve().parents[1]).resolve()
    guard_self = Path(__file__).resolve()
    actual_guard_sha256 = _compute_file_sha256(guard_self)
    expected_hash = _resolve_expected_guard_sha256(expected_guard_sha256)
    guard_hash_matched = (expected_hash is not None and actual_guard_sha256 == expected_hash)
    initial_files = _iter_python_files(targets, repo_root)
    queue = list(initial_files)
    visited: set[Path] = set()
    ordered_files: list[Path] = []
    matches: list[dict] = []
    import_hits = 0
    string_hits = 0
    self_string_scan_skipped = False

    while queue:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)
        ordered_files.append(current)
        rel_str = str(current.relative_to(repo_root)).replace('\\', '/') if current.is_relative_to(repo_root) else str(current)
        imports, local_deps = _extract_imports(current, repo_root)
        for lineno, mod_name in imports:
            mod_cf = mod_name.casefold()
            for tok in SCAN_FORBIDDEN_IMPORT_TOKENS:
                if tok in mod_cf:
                    import_hits += 1
                    matches.append({
                        'file': rel_str,
                        'line': lineno,
                        'kind': 'import',
                        'pattern': tok,
                        'snippet': mod_name,
                    })
                    break
        for dep in local_deps:
            if dep not in visited:
                queue.append(dep)
        if current.resolve() == guard_self and guard_hash_matched:
            self_string_scan_skipped = True
            continue
        lines = current.read_text(encoding='utf-8', errors='replace').splitlines()
        for lineno, line in enumerate(lines, 1):
            for pat_name, pat_rx in SCAN_FORBIDDEN_PATTERNS:
                if pat_rx.search(line):
                    string_hits += 1
                    matches.append({
                        'file': rel_str,
                        'line': lineno,
                        'kind': 'string',
                        'pattern': pat_name,
                        'snippet': line.strip()[:160],
                    })
                    break

    return {
        'audit_guard_sha256': actual_guard_sha256,
        'expected_guard_sha256': expected_hash,
        'guard_hash_matched': guard_hash_matched,
        'scanned_files': len(initial_files),
        'import_chain_files': len(ordered_files),
        'import_hits': import_hits,
        'string_hits': string_hits,
        'total_hits': import_hits + string_hits,
        'self_string_scan_skipped': self_string_scan_skipped,
        'matches': matches,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Holdout/protocol static scanner and audit guard.')
    parser.add_argument('--scan', nargs='*', default=None, help='Files or directories to scan.')
    parser.add_argument('--expected-guard-sha256', default=None, help='Expected SHA-256 of eval/_audit_guard.py.')
    args = parser.parse_args(argv)
    if args.scan is not None:
        result = scan_targets(args.scan, expected_guard_sha256=args.expected_guard_sha256)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result['guard_hash_matched']:
            return 1
        return 0 if result['total_hits'] == 0 else 1
    parser.print_help()
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
