from scripts import verify


def test_verify_m20_command_passes_configured_receipt(tmp_path, monkeypatch):
    receipt = tmp_path / "protocol receipt.json"
    seen = []

    def capture(steps):
        seen.extend(command for name, command, _ in steps if name == verify.M20_PREFLIGHT_STEP)
        return 0

    monkeypatch.setattr(verify, "run_steps", capture)
    assert verify.main(["--m20-protocol-receipt", str(receipt)]) == 0
    assert len(seen) == 1
    assert seen[0][-2:] == ["--protocol-receipt", str(receipt)]


def test_verify_m20_fails_without_receipt_even_with_inherited_setting(monkeypatch, capsys):
    monkeypatch.setenv("M20_PROTOCOL_RECEIPT", "inherited.json")
    monkeypatch.setattr(verify, "source_snapshot", lambda _: {"files": {}, "git_commit": "fixture"})

    def unexpected_subprocess(*args, **kwargs):
        raise AssertionError("M2.0 must not launch without an explicit receipt")

    monkeypatch.setattr(verify, "run_bounded", unexpected_subprocess)
    selected = [step for step in verify.steps_for(None) if step[0] == verify.M20_PREFLIGHT_STEP]
    assert verify.run_steps(selected) == 1
    output = capsys.readouterr().out
    assert "Missing M2.0 protocol receipt. Provide --m20-protocol-receipt" in output
    assert "RESULT exit=2" in output
