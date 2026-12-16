import hashlib
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from scripts.reclaim_expired_requests import AuditResultPending, check_audit_queue, file_audit


@pytest.mark.parametrize("terminal", ["committed", "rolled_back"])
def test_runtime_receipt_and_independent_review(tmp_path, monkeypatch, terminal):
    key = b"fixture-approval-key"
    audit = file_audit(tmp_path, "prior", key)
    event = {"batch_id": "prior", "operator": "operator"}
    audit("intent", event)
    audit(terminal, event)
    check_audit_queue(tmp_path, "new", key)

    receipt_path = tmp_path / f"prior.{terminal}.json"
    receipt = json.loads(receipt_path.read_bytes())
    del receipt["receipt_mac"]
    receipt_path.write_text(json.dumps(receipt))
    with pytest.raises(AuditResultPending):
        check_audit_queue(tmp_path, "new", key)

    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    monkeypatch.setenv("DRAMA_OPS_REVIEW_PUBLIC_KEY", public.hex())
    monkeypatch.setenv("DRAMA_OPS_REVIEWER_ID", "reviewer")
    intent_path = tmp_path / "prior.intent.json"
    body = {"batch_id": "prior", "intent_sha256": hashlib.sha256(intent_path.read_bytes()).hexdigest(),
            "executor": "operator", "reviewer": "reviewer", "decision": "confirmed_" + terminal}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    signature = private.sign(b"dramadata/reclaim/review/v1\0" + payload)
    (tmp_path / "prior.review.json").write_text(json.dumps({"review": body, "signature": signature.hex()}))
    check_audit_queue(tmp_path, "new", key)
    for setting in ("DRAMA_OPS_REVIEW_PUBLIC_KEY", "DRAMA_OPS_REVIEWER_ID"):
        with monkeypatch.context() as config:
            config.delenv(setting)
            with pytest.raises(AuditResultPending):
                check_audit_queue(tmp_path, "new", key)
    with pytest.raises(AuditResultPending, match="already used"):
        check_audit_queue(tmp_path, "prior", key)
    original = intent_path.read_bytes()
    intent_path.write_bytes(original + b"\n")
    with pytest.raises(AuditResultPending):
        check_audit_queue(tmp_path, "new", key)
    intent_path.write_bytes(original)
    (tmp_path / "prior.review.json").write_text("{")
    with pytest.raises(AuditResultPending):
        check_audit_queue(tmp_path, "new", key)
