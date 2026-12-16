from scripts.provenance import source_snapshot


def test_snapshot_detects_uncommitted_source_change_without_reading_secrets(tmp_path):
    import subprocess
    subprocess.run(['git','init',str(tmp_path)],check=True,capture_output=True)
    (tmp_path/'agent').mkdir();source=tmp_path/'agent'/'example.py';source.write_text('x=1')
    (tmp_path/'eval').mkdir();budget=tmp_path/'eval'/'live_budget.py';budget.write_text('limit=20')
    (tmp_path/'.env').write_text('API_KEY=never-read-this')
    before=source_snapshot(tmp_path)
    source.write_text('x=2')
    budget.write_text('limit=21')
    after=source_snapshot(tmp_path)
    assert before['files']['agent/example.py']!=after['files']['agent/example.py']
    assert before['files']['eval/live_budget.py']!=after['files']['eval/live_budget.py']
    assert '.env' not in before['files']
    assert 'never-read-this' not in str(before)
