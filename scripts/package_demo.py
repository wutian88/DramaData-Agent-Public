"""Build an offline Linux demo image from the trusted project venv. No registry or secrets."""
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def build(tag):
    if sys.platform != 'linux' or sys.prefix == sys.base_prefix:
        raise RuntimeError('Run with the project virtual environment on Linux')
    runtime = Path(sys.executable).resolve()
    std = Path(sysconfig.get_path('stdlib'))
    packages = Path(sysconfig.get_path('purelib'))
    if runtime.parent != Path('/usr/bin') or not std.is_relative_to('/usr/lib'):
        raise RuntimeError('This local packager expects Ubuntu system Python')
    libs = set()
    for binary in [runtime, *(std / 'lib-dynload').glob('*.so'), *packages.rglob('*.so')]:
        if not binary.is_file():
            continue
        linked = subprocess.run(['ldd', str(binary)], capture_output=True, text=True, check=False)
        for path in re.findall(r'(/[^\s]+) \(0x', linked.stdout):
            path = Path(os.path.normpath(path))
            if str(path).startswith(('/lib/', '/lib64/', '/usr/lib/')) and path.is_file():
                libs.add(path)
    with tempfile.TemporaryFile() as image:
        with tarfile.open(fileobj=image, mode='w', dereference=True) as tar:
            def add(source, dest):
                tar.add(source, arcname=dest, recursive=False)

            add(runtime, 'usr/bin/python')
            for lib in sorted(libs):
                add(lib, str(lib).lstrip('/'))
            for base, prefix in ((std, str(std).lstrip('/')), (packages, 'packages')):
                for path in base.rglob('*'):
                    rel = path.relative_to(base)
                    if path.is_symlink() or not path.is_file() or '__pycache__' in rel.parts:
                        continue
                    if path.name.startswith('.') or path.name in ('direct_url.json', 'pyvenv.cfg'):
                        continue
                    if rel.parts[0] in ('pip', 'ensurepip', 'site-packages'):
                        continue
                    add(path, prefix + '/' + rel.as_posix())
            for folder in ('agent', 'app', 'warehouse', 'scripts', 'governance', 'simulator', 'metrics', 'docs/knowledge'):
                for path in (ROOT / folder).rglob('*'):
                    if path.is_file() and not path.is_symlink() and path.suffix in ('.py', '.yaml', '.json', '.sql'):
                        add(path, 'srv/' + path.relative_to(ROOT).as_posix())
            for name, value in [('etc/passwd', 'demo:x:10001:10001:demo:/tmp:/bin/false\n'),
                                ('etc/group', 'demo:x:10001:\n')]:
                member = tarfile.TarInfo(name)
                member.size = len(value)
                tar.addfile(member, io.BytesIO(value.encode()))
            for name in ('tmp', 'state'):
                member = tarfile.TarInfo(name)
                member.type = tarfile.DIRTYPE
                member.uid = member.gid = 10001
                member.mode = 0o700
                tar.addfile(member)
        image.seek(0)
        subprocess.run(['docker', 'image', 'import', '--change', 'WORKDIR /srv',
                        '--change', 'USER 10001:10001', '--change', 'ENV PYTHONPATH=/packages:/srv',
                        '--change', 'ENV HOME=/tmp', '--change', 'ENV PYTHONDONTWRITEBYTECODE=1',
                        '--change', 'ENTRYPOINT ' + json.dumps(['/usr/bin/python']), '-', tag],
                       stdin=image, check=True, timeout=240)


if __name__ == '__main__':
    build('dramadata-local:stage25')
