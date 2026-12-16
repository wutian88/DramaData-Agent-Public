"""Bind engineering logs to source bytes; never inspect environment files."""
import hashlib
from pathlib import Path
import subprocess


def source_snapshot(root):
    root=Path(root)
    def git(*args):
        result=subprocess.run(['git',*args],cwd=root,capture_output=True,text=True,encoding='utf-8',errors='replace')
        return result.stdout.strip() if result.returncode==0 else None
    files={}
    for path in sorted((root/'eval').glob('*.py')):
        files[path.relative_to(root).as_posix()]=hashlib.sha256(path.read_bytes()).hexdigest()
    for folder in ('agent','metrics','eval/gold','eval/protocols','warehouse','simulator','governance','scripts','tests','infra','docs/knowledge'):
        for path in sorted((root/folder).rglob('*')):
            if path.is_file() and (path.suffix in ('.py','.json','.yaml','.yml','.sql','.toml') or path.name.startswith('Dockerfile')) and '__pycache__' not in path.parts:
                files[path.relative_to(root).as_posix()]=hashlib.sha256(path.read_bytes()).hexdigest()
    for name in ('Makefile','pyproject.toml','requirements.txt','requirements-tested.txt','requirements-knowledge.txt','docker-compose.yml','compose.yaml'):
        path=root/name
        if path.is_file():files[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    status=git('status','--porcelain')
    return dict(git_commit=git('rev-parse','HEAD'),dirty=bool(status),git_status_porcelain=status,files=files)
