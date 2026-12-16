"""Read-only validation for the recorded Gemini extensions. No online authorization."""

import json
from pathlib import Path

from .gemini import digest


# Bind each extension to the audited historical approval and effective limits.
_EXTENSIONS = {
    3: ('new_limits', '01577388bc51e556876e96f19efaedb5df9c1fe492c3fa531622415a0051afab'),
    4: ('effective_limits', 'f97bcf79edfe4af4b0e413db22c0a3627ee3135161f8fc8dee3ddc9bda7574ff'),
    5: ('effective_limits', 'e63ce342048f940d88467acb66d6b54eb5dc81b56dd69b8d8a9af6e20fb378fc'),
}
_LIMIT_FIELDS = {'max_requests', 'max_input_items', 'max_input_tokens'}


def historical_limits(ledger_path: Path, extension: int, *, usage: dict) -> dict:
    """Validate receipt counters against a recorded extension, without mutating inputs."""
    if type(extension) is not int or extension not in _EXTENSIONS:
        raise ValueError('unknown historical Gemini extension')
    field, expected_digest = _EXTENSIONS[extension]
    try:
        ledger = json.loads(ledger_path.read_bytes())
        envelope = ledger['limits']
        if 'query_channel_schema' in envelope:
            schema = envelope['query_channel_schema']
            if type(schema) is not int or schema != 3:
                raise ValueError('unsupported historical Gemini query channel schema')
        record = ledger['budget_extensions'][extension]
        limits = record[field]
        approval = record['approval']
        if (digest(record) != expected_digest or approval['approved'] is not True
                or digest(approval) != record['approval_sha256']):
            raise ValueError('unrecognized historical Gemini approval')
    except (KeyError, IndexError, TypeError, OSError) as exc:
        raise ValueError('incomplete historical Gemini ledger') from exc

    if (set(limits) != _LIMIT_FIELDS
            or any(type(value) is not int or value <= 0 for value in limits.values())
            or limits['max_input_tokens'] != limits['max_input_items'] * 2048):
        raise ValueError('invalid historical Gemini limits')
    if set(usage) != {'requests', 'quota_units', 'known_tokens', 'reserved_unknown_tokens'}:
        raise ValueError('incomplete historical Gemini counters')
    if any(type(value) is not int or value < 0 for value in usage.values()):
        raise ValueError('invalid historical Gemini counters')
    if (usage['requests'] > limits['max_requests']
            or usage['quota_units'] > limits['max_input_items']
            or usage['known_tokens'] + usage['reserved_unknown_tokens'] > limits['max_input_tokens']):
        raise ValueError('historical Gemini usage exceeds extension limits')
    return dict(limits)
