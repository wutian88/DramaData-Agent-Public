"""Populate only the isolated Compose demo volume, never a configured user warehouse."""
from pathlib import Path
from agent.knowledge.backends import create_store
from warehouse.engine import Warehouse


def main():
    base = Path('/state')
    if not base.is_dir() or not any(line.split()[4] == '/state' for line in Path('/proc/self/mountinfo').read_text().splitlines()):
        raise RuntimeError('An isolated /state volume is required')
    wh = Warehouse(base / 'warehouse', storage='local')
    if not wh.current_batch():
        wh.build(profile='smoke', batch_id='demo-initial')
    store = create_store('fake', base / 'knowledge', Path.cwd())
    if (store.base / 'CURRENT.json').exists():
        store.open()
    else:
        store.build()


if __name__ == '__main__':
    main()
