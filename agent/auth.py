"""One server-side policy used by catalog, retrieval, and SQL authorization."""
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

@dataclass(frozen=True)
class Principal:
    user_id: str
    role: str

TABLE_COLUMNS = {
 'dwd_users': frozenset('user_id install_date install_channel_id install_campaign_id region'.split()),
 'dwd_activity': frozenset('event_id user_id dt drama_id event_type ingest_time'.split()),
 'dwd_orders': frozenset('order_id user_id amount_cents status pay_time dt'.split()),
 'dwd_refunds': frozenset('refund_id order_id user_id amount_cents refund_time dt'.split()),
 'dwd_ad_revenue': frozenset('event_id user_id drama_id amount_cents dt'.split()),
 'dwd_spend': frozenset('campaign_id channel_id dt spend_cents installs impressions clicks'.split()),
}
METRIC_IDS = frozenset('dau new_users retention_d1 pay_users pay_rate gross_pay refund_amount net_pay_revenue ad_revenue ad_spend cpa roas_d7 play_count unlock_rate arpu arppu ctr retention_d7 roi_d7'.split())
ROLE_POLICY = {
 'content': {'metrics': frozenset('dau new_users retention_d1'.split()), 'tables': {t: TABLE_COLUMNS[t] for t in ('dwd_users','dwd_activity')}},
 'ads': {'metrics': frozenset('new_users ad_spend cpa roas_d7'.split()), 'tables': {
   'dwd_users': TABLE_COLUMNS['dwd_users'], 'dwd_spend': TABLE_COLUMNS['dwd_spend'],
   'dwd_orders': frozenset('user_id amount_cents status dt pay_time'.split()),
   'dwd_refunds': frozenset('user_id amount_cents dt refund_time'.split()),
   'dwd_ad_revenue': frozenset('user_id amount_cents dt'.split())}},
 'finance': {'metrics': METRIC_IDS, 'tables': dict(TABLE_COLUMNS)},
 'admin': {'metrics': METRIC_IDS, 'tables': dict(TABLE_COLUMNS)},
}
# Demo credentials only. Only digests are retained in the lookup table.
_TOKEN_IDENTITIES = {
 hashlib.sha256(('demo-'+role).encode()).hexdigest(): Principal('demo-'+role,role)
 for role in ROLE_POLICY
}

_ENV=object()

def _identities(path=_ENV):
    if path is _ENV:
        path=os.environ.get('DRAMA_AUTH_CONFIG')
    if not path:
        if os.getenv('ALLOW_DEMO_AUTH')!='1': raise ValueError('Authentication configuration required')
        return _TOKEN_IDENTITIES
    try:
        entries=json.loads(Path(path).read_text(encoding='utf-8'))['credentials']
        identities={}
        if not isinstance(entries,list) or not entries: raise ValueError()
        for entry in entries:
            digest,user,role=entry['sha256'],entry['user_id'],entry['role']
            if not isinstance(digest,str) or not re.fullmatch('[0-9a-f]{64}',digest) or not isinstance(user,str) or not user or role not in ROLE_POLICY or digest in identities:
                raise ValueError()
            identities[digest]=Principal(user,role)
        return identities
    except (OSError,ValueError,KeyError,TypeError):
        raise ValueError('Invalid authentication configuration') from None

def load_identities():
    return _identities()


class IdentitySource:
    """Identities loaded at startup and re-read when DRAMA_AUTH_CONFIG changes on disk.

    Revoking or downgrading a credential takes effect on the next request without restart.
    A config that becomes unreadable/invalid fails closed (no identities) instead of
    silently keeping stale credentials.
    """
    def __init__(self):
        import threading
        self._lock = threading.Lock()
        self._path = os.environ.get('DRAMA_AUTH_CONFIG')
        self._identities = _identities()  # startup failure stays loud
        self._stamp = self._stat()
        self.healthy = True
        self.reloads = 0

    def _stat(self):
        if not self._path:
            return None
        try:
            st = os.stat(self._path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return ('missing',)

    def current(self):
        if not self._path:
            return self._identities
        stamp = self._stat()
        if stamp != self._stamp:
            with self._lock:
                if stamp != self._stamp:
                    try:
                        self._identities = _identities(self._path)
                        self.healthy = True
                    except ValueError:
                        self._identities = {}
                        self.healthy = False
                    self._stamp = stamp
                    self.reloads += 1
        return self._identities

def authenticate(token: str, identities=None) -> Principal:
    if not isinstance(token,str) or not token or len(token)>4096:
        raise ValueError('Invalid credential')
    digest=hashlib.sha256(token.encode()).hexdigest()
    for stored, principal in (load_identities() if identities is None else identities).items():
        if hmac.compare_digest(stored,digest):
            return principal
    raise ValueError('Invalid credential')

def allowed_metric(principal: Principal, metric_name: str) -> bool:
    return metric_name in ROLE_POLICY.get(principal.role,{}).get('metrics',())

def visible_tables(principal: Principal) -> dict:
    return {table: frozenset(columns) for table,columns in ROLE_POLICY.get(principal.role,{}).get('tables',{}).items()}


def policy_version():
    value={role:{'metrics':sorted(spec['metrics']),'tables':{t:sorted(cols) for t,cols in sorted(spec['tables'].items())}} for role,spec in sorted(ROLE_POLICY.items())}
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()
