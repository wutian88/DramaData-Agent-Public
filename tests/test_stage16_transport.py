import http.client
import json
import socket
import ssl
import urllib.error
import urllib.request

import pytest

from agent.llm import BudgetStopped, CompatibleLLM
from agent.llm.diagnostics import failure_category
from scripts.model_check import inspect_ledger, probe


@pytest.mark.parametrize("reason,category", [
    (socket.gaierror(-3, "private"), "dns"),
    (ssl.SSLCertVerificationError("private"), "certificate"),
    (ssl.SSLError("private"), "tls"),
    (TimeoutError("private"), "open_timeout"),
    (ConnectionRefusedError("private"), "connection_refused"),
    (ConnectionResetError("private"), "connection_reset"),
    ("private", "unclassified"),
])
def test_transport_is_sanitized_and_not_retried(monkeypatch, tmp_path, reason, category):
    path = tmp_path / "ledger.json"
    for k, v in dict(LLM_API_KEY="private-key", LLM_MODEL="stub", LLM_ALLOW_LIVE="1",
                     LLM_BASE_URL="https://example.invalid/v1", LLM_BUDGET_LEDGER=str(path),
                     LLM_EVIDENCE_DIR=str(tmp_path), LLM_MAX_TOKENS="512",
                     LLM_BUDGET_OUTPUT_RESERVATION="512").items():
        monkeypatch.setenv(k, v)
    attempts = []

    def fail(*a, **kw):
        attempts.append(1)
        raise urllib.error.URLError(reason)

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    client = CompatibleLLM()
    with pytest.raises(RuntimeError, match="URLError"):
        client.generate("private-prompt")
    with pytest.raises(BudgetStopped):
        client.generate("blocked")
    assert attempts == [1]
    evidence, = tmp_path.glob("*.outcome.json")
    result = json.loads(evidence.read_text())
    assert (result["phase"], result["category"]) == ("open", category)
    assert result["elapsed_ms"] >= 0
    assert all("private" not in p.read_text() for p in tmp_path.glob("*.json"))
    original = path.read_bytes()
    summary = inspect_ledger(path)
    assert summary["total_tokens"] is None and summary["blocked_by"] == ["usage_unresolved"]
    assert path.read_bytes() == original


def test_phase_classification():
    assert failure_category(TimeoutError(), "read") == "read_timeout"
    assert failure_category(http.client.IncompleteRead(b""), "read") == "incomplete_read"
    assert failure_category(ValueError(), "decode") == "response_format"


def test_probe_dns_failure(monkeypatch):
    def fail(*a, **kw):
        raise socket.gaierror(-3, "secret")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    result = probe()
    assert result["phase"] == "dns" and not result["verified"] and "secret" not in str(result)


def test_invalid_and_exhausted_ledger(tmp_path):
    path = tmp_path / "budget.json"
    state = dict(calls=[dict(status="known", tokens=10)], max_tokens=10, max_requests=1, known_tokens=10)
    path.write_text(json.dumps(state))
    assert inspect_ledger(path)["blocked_by"] == ["request_cap", "token_cap"]
    path.write_text(json.dumps(dict(state, known_tokens=9)))
    with pytest.raises(ValueError):
        inspect_ledger(path)
