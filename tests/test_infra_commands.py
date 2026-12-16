def test_up_never_downloads_or_builds():
    from scripts.infra import compose_commands
    command=compose_commands('up')[0]
    assert '--no-build' in command
    assert command[command.index('--pull')+1]=='never'
    assert '--build' not in command


def test_cold_start_wait_finishes_before_process_and_gate_timeouts(monkeypatch):
    import sys
    from types import SimpleNamespace
    from scripts import infra

    calls = []

    def record_command(command, *, cwd, timeout):
        calls.append((command, timeout))
        return 0

    monkeypatch.setattr(sys, 'argv', ['infra', 'up'])
    monkeypatch.setattr(infra.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(infra, 'run_bounded', record_command)
    infra.main()
    (command, process_timeout), = calls
    compose_wait = int(command[command.index('--wait-timeout') + 1])
    assert 510 <= compose_wait < process_timeout < 600


def test_pull_separates_base_images_and_custom_builds():
    from scripts.infra import compose_commands
    commands=compose_commands('pull')
    assert len(commands)==2
    assert commands[0][-4:]==['pull','namenode','datanode','postgres']
    assert commands[1][-3:]==['build','spark','metastore']
