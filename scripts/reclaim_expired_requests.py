"""Preview or reclaim an approved batch of expired application requests."""
import argparse
import hashlib
import hmac
import json
import os
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

class AuditResultPending(RuntimeError):
    pass


SELECT_REQUEST = """
SELECT id, owner, session_id, status,
       lease_until < CURRENT_TIMESTAMP AS expired,
       lease_until < CURRENT_TIMESTAMP - INTERVAL '24 hours' AS old_enough, lease_until
FROM app_state.requests WHERE id = %s
"""
RECLAIM_REQUEST = """
UPDATE app_state.requests
SET status = 'outcome_unknown', completed_at = CURRENT_TIMESTAMP
WHERE id = %s AND owner = %s AND session_id = %s
  AND status = 'running' AND lease_until = %s AND lease_until < CURRENT_TIMESTAMP
RETURNING id, status, completed_at
"""


def verify_ticket(ticket, signature, key, ticket_id, operator, request_ids):
    """Validate the ticket issued by the approval authority, including total scope."""
    if not key:
        raise ValueError('Approval verification key is required')
    encoded = json.dumps(ticket, sort_keys=True, separators=(',', ':')).encode()
    expected = hmac.new(key, encoded, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError('Invalid ticket signature')
    scope = ticket['request_ids']
    if (not isinstance(scope, list) or any(not isinstance(item, str) or not item for item in scope)
            or len(set(scope)) != len(scope)):
        raise ValueError('Invalid ticket scope')
    expires = datetime.fromisoformat(ticket['expires_at'])
    if (ticket['ticket_id'] != ticket_id or ticket['operator'] != operator
            or not set(request_ids) <= set(scope) or expires.tzinfo is None
            or expires <= datetime.now(timezone.utc)):
        raise ValueError('Ticket expired or does not match execution identity and scope')
    return len(scope), ticket.get('approved_by')


def run_batch(connection, request_ids, *, operator, ticket_id, batch_id, audit,
              approval=None, approved_by=None, execute=False):
    """Call with an idle autocommit connection authenticated as the ops role."""
    if not request_ids or len(request_ids) > 10 or len(set(request_ids)) != len(request_ids):
        raise ValueError('Supply one to ten distinct request IDs')
    if execute and (approval is None or not operator or not ticket_id or not batch_id):
        raise ValueError('Verified ticket and execution identity are required')
    event = dict(operator=operator, ticket_id=ticket_id, batch_id=batch_id,
                 request_ids=request_ids, approved_by=approved_by)
    result = {'affected': [], 'skipped': [], 'eligible': []}
    intent_written = False
    body_finished = False
    try:
        with connection.transaction():
            if not execute:
                connection.execute('SET TRANSACTION READ ONLY')
            connection.execute("SET LOCAL TIME ZONE 'UTC'")
            candidates = []
            for request_id in sorted(request_ids):
                row = connection.execute(SELECT_REQUEST, (request_id,)).fetchone()
                if row is None or row[3] != 'running' or not row[4]:
                    reason = 'missing' if row is None else 'terminal' if row[3] != 'running' else 'not_expired'
                    result['skipped'].append({'id': request_id, 'reason': reason})
                    continue
                candidates.append(row)
            result['eligible'] = [row[0] for row in candidates]
            if execute:
                scope_size, signed_approver = approval
                needs_review = scope_size > 10 or any(not row[5] for row in candidates)
                if (needs_review or approved_by is not None) and (
                        not approved_by or approved_by == operator or approved_by != signed_approver):
                    audit('rejected', event | {'reason': 'approval_required_or_mismatched'})
                    raise PermissionError('Independent approval required')
                audit('intent', event | {'eligible': result['eligible']})
                intent_written = True
                for row in candidates:
                    updated = connection.execute(RECLAIM_REQUEST, (row[0], row[1], row[2], row[6])).fetchone()
                    if updated is None:
                        result['skipped'].append({'id': row[0], 'reason': 'concurrent_change'})
                    else:
                        result['affected'].append({'id': updated[0], 'before': 'running',
                                                   'after': updated[1], 'completed_at': updated[2].isoformat()})
            body_finished = True
    except Exception as error:
        if intent_written:
            audit('commit_unknown' if body_finished else 'rolled_back',
                  event | {'error_type': type(error).__name__})
        raise
    if execute:
        try:
            audit('committed', event | result)
        except OSError as error:
            raise AuditResultPending('Database committed; audit result pending reconciliation') from error
    return result


def signed_bytes(domain, data):
    payload = json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return domain + b'\0' + payload.encode('utf-8')


def receipt_mac(key, record):
    return hmac.new(key, signed_bytes(b'dramadata/reclaim/receipt/v1', record), hashlib.sha256).hexdigest()


def file_audit(directory, batch_id, key):
    """Durable isolated-validation sink. Production requires an external audit adapter."""
    if not batch_id or not all(char.isascii() and (char.isalnum() or char in '-_') for char in batch_id):
        raise ValueError('Invalid batch ID')
    directory.mkdir(parents=True, exist_ok=True)

    def write(kind, event):
        record = event | {'event': kind, 'timestamp': datetime.now(timezone.utc).isoformat()}
        if kind in ('committed', 'rolled_back'):
            intent = (directory / f'{batch_id}.intent.json').read_bytes()
            record['intent_sha256'] = hashlib.sha256(intent).hexdigest()
            record['receipt_mac'] = receipt_mac(key, record)
        with (directory / f'{batch_id}.{kind}.json').open('x', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
    return write


def read_record(path):
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def reviewed(directory, existing_id, digest, operator):
    """Only the pinned reviewer public key is available to the runner."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    envelope = read_record(directory / f'{existing_id}.review.json')
    if not envelope:
        return False
    reviewer = os.environ.get('DRAMA_OPS_REVIEWER_ID')
    body = envelope.get('review')
    if (not isinstance(body, dict) or not operator or not reviewer or reviewer == operator
            or body.get('reviewer') != reviewer or body.get('executor') != operator
            or body.get('batch_id') != existing_id or body.get('intent_sha256') != digest
            or body.get('decision') not in ('confirmed_committed', 'confirmed_rolled_back')):
        return False
    try:
        public_key = bytes.fromhex(os.environ.get('DRAMA_OPS_REVIEW_PUBLIC_KEY', ''))
        signature = bytes.fromhex(envelope['signature'])
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            signature, signed_bytes(b'dramadata/reclaim/review/v1', body))
    except (KeyError, ValueError, TypeError, InvalidSignature):
        return False
    return True


def check_audit_queue(directory, batch_id, key):
    """Fail closed when a prior intent has no valid terminal audit record."""
    for path in sorted(directory.glob('*.intent.json')):
        existing_id = path.name.removesuffix('.intent.json')
        if existing_id == batch_id:
            raise AuditResultPending(f'Batch ID already used: {batch_id}; do not resubmit')
        intent = path.read_bytes()
        digest = hashlib.sha256(intent).hexdigest()
        for terminal in ('committed', 'rolled_back'):
            outcome = directory / f'{existing_id}.{terminal}.json'
            record = read_record(outcome)
            mac = record.pop('receipt_mac', None)
            if (record.get('batch_id') == existing_id and record.get('event') == terminal
                    and record.get('intent_sha256') == digest and isinstance(mac, str)
                    and mac.isascii() and hmac.compare_digest(mac, receipt_mac(key, record))):
                break
        else:
            original = json.loads(intent)
            if not (isinstance(original, dict) and original.get('event') == 'intent'
                    and original.get('batch_id') == existing_id
                    and reviewed(directory, existing_id, digest, original.get('operator'))):
                raise AuditResultPending(f'Batch pending reconciliation: {existing_id}; writes blocked')


def main():
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request-id', action='append', required=True)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--operator')
    parser.add_argument('--ticket-id')
    parser.add_argument('--batch-id')
    parser.add_argument('--approved-by')
    parser.add_argument('--approval-file', type=Path)
    parser.add_argument('--audit-dir', type=Path)
    args = parser.parse_args()
    dsn = os.environ['DRAMA_OPS_DSN']
    details = conninfo_to_dict(dsn)
    if details.get('host') != '127.0.0.1' or details.get('hostaddr') not in (None, '127.0.0.1') or not (
            details.get('dbname', '').startswith('dramadata_ops_isolated_')):
        raise ValueError('Local isolated validation database required')
    approval = None
    audit = None
    if args.execute:
        if not all((args.operator, args.ticket_id, args.batch_id, args.approval_file, args.audit_dir)):
            parser.error('Execution requires operator, ticket, batch, approval file and audit directory')
        envelope = json.loads(args.approval_file.read_text(encoding='utf-8'))
        key = os.environ['DRAMA_OPS_APPROVAL_KEY'].encode()
        approval = verify_ticket(envelope['ticket'], envelope['signature'], key, args.ticket_id,
                                 args.operator, args.request_id)
        audit = file_audit(args.audit_dir, args.batch_id, key)
    lock = nullcontext()
    if args.execute:
        import portalocker
        lock = portalocker.Lock(str(args.audit_dir / 'execution.lock'), timeout=3)
    with lock:
        if args.execute:
            check_audit_queue(args.audit_dir, args.batch_id, key)
        with psycopg.connect(dsn, autocommit=True, connect_timeout=3) as connection:
            if connection.execute('SELECT current_user').fetchone()[0] != 'drama_app_ops':
                raise PermissionError('Connect as drama_app_ops')
            result = run_batch(connection, args.request_id, operator=args.operator,
                               ticket_id=args.ticket_id, batch_id=args.batch_id, audit=audit,
                               approval=approval, approved_by=args.approved_by, execute=args.execute)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except AuditResultPending as error:
        print(str(error), file=sys.stderr)
        sys.exit(3)
