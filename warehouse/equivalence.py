"""Canonical row-multiset fingerprints; no cleaning or metric logic."""
import hashlib,json
from collections import Counter
def fingerprint(rows,columns):
    counts=Counter(json.dumps([row.get(c) for c in columns],ensure_ascii=False,separators=(',',':'),allow_nan=False) for row in rows)
    encoded=json.dumps(sorted(counts.items()),ensure_ascii=False,separators=(',',':')).encode()
    return {'rows':sum(counts.values()),'sha256':hashlib.sha256(encoded).hexdigest()}
