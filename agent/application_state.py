"""PostgreSQL application persistence. The business warehouse is independent."""
from datetime import datetime, timedelta, timezone
import uuid

from agent.auth import policy_version
from agent.hitl import (
    ALLOWED_REASON_CODES,
    ALLOWED_ROUTES,
    HITLRecordCorruptedError,
    authorize_hitl_case_row,
    hitl_content_sha256,
    normalize_idempotency_key,
    validate_hitl_metric_input,
    verify_existing_hitl_replay,
)
from agent.trace_auth import wrap_trace_envelope


class SessionBusy(RuntimeError):
    pass


class ApplicationStateUnavailableError(RuntimeError):
    pass


class PgApplicationState:
    def __init__(self, dsn):
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
        from psycopg_pool import ConnectionPool

        self._jsonb = Jsonb
        self._pool = ConnectionPool(
            dsn,
            kwargs={'row_factory': dict_row, 'connect_timeout': 3,
                    'options': '-c statement_timeout=3000 -c lock_timeout=1000'},
            min_size=0, max_size=4, timeout=3, open=True,
        )

    def close(self):
        self._pool.close()

    def get_session(self, session_id):
        with self._pool.connection() as db:
            return db.execute(
                'SELECT owner, plan, extract(epoch from updated)::double precision AS updated FROM app_state.sessions WHERE id=%s',
                (session_id,),
            ).fetchone()

    def begin(self, request_id, session_id, owner, now):
        created = datetime.fromtimestamp(now, timezone.utc)
        # Expired running requests cannot block the session forever.
        with self._pool.connection() as db:
            inserted = db.execute(
                'INSERT INTO app_state.sessions (id, owner, updated) VALUES (%s,%s,%s) '
                'ON CONFLICT (id) DO NOTHING RETURNING plan',
                (session_id, owner, created),
            ).fetchone()
            # A newly inserted session cannot own a prior request (composite FK).
            if inserted is None:
                db.execute(
                    """UPDATE app_state.requests SET status='outcome_unknown', completed_at=%s
                       WHERE session_id=%s AND owner=%s AND status='running' AND lease_until <= %s""",
                    (created, session_id, owner, created),
                )
            row = db.execute(
                """INSERT INTO app_state.requests (id, session_id, owner, status, created_at, lease_until)
                   VALUES (%s,%s,%s,'running',%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                (request_id, session_id, owner, created, created + timedelta(minutes=5)),
            ).fetchone()
            if row is None:
                raise SessionBusy()
            if inserted is not None:
                return inserted['plan']
            # Read after claiming the unique running slot, within this transaction.
            return db.execute(
                'SELECT plan FROM app_state.sessions WHERE id=%s AND owner=%s',
                (session_id, owner),
            ).fetchone()['plan']

    def finish(
        self,
        request_id,
        session_id,
        owner,
        payload,
        *,
        status,
        plan=None,
        expected_policy_version: str | None = None,
    ):
        current_policy = policy_version()
        if expected_policy_version is not None and current_policy != expected_policy_version:
            raise PermissionError('授权版本已变化，请重新请求')
        now = datetime.now(timezone.utc)
        with self._pool.connection() as db:
            row = db.execute(
                """UPDATE app_state.requests SET status=%s, completed_at=%s
                   WHERE id=%s AND session_id=%s AND owner=%s AND status='running'
                         AND lease_until > %s RETURNING id""",
                (status, now, request_id, session_id, owner, now),
            ).fetchone()
            if row is None:
                raise RuntimeError('request no longer owns running state')
            current_policy = policy_version()
            if expected_policy_version is not None and current_policy != expected_policy_version:
                raise PermissionError('授权版本已变化，请重新请求')
            db.execute(
                'INSERT INTO app_state.traces (id, owner, payload, created) VALUES (%s,%s,%s,%s)',
                (request_id, owner, self._jsonb(wrap_trace_envelope(payload, current_policy)), now),
            )
            if plan is not None:
                db.execute(
                    'UPDATE app_state.sessions SET plan=%s, updated=%s WHERE id=%s AND owner=%s',
                    (self._jsonb(plan), now, session_id, owner),
                )

    def recent_traces(self, owner):
        with self._pool.connection() as db:
            return db.execute(
                """SELECT id, extract(epoch from created)::double precision AS created,
                          payload->'result' AS result
                   FROM app_state.traces WHERE owner=%s ORDER BY created DESC, id DESC LIMIT 60""",
                (owner,),
            ).fetchall()

    def get_trace(self, trace_id):
        with self._pool.connection() as db:
            return db.execute(
                'SELECT owner, payload FROM app_state.traces WHERE id=%s', (trace_id,),
            ).fetchone()

    def _run_hitl_db(self, fn):
        """Execute a HITL database operation, mapping driver/pool failures narrowly."""
        try:
            with self._pool.connection() as db:
                return fn(db)
        except (OSError, RuntimeError) as exc:
            raise ApplicationStateUnavailableError('应用状态库不可用') from exc
        except Exception as exc:
            if getattr(type(exc), '__module__', '').startswith('psycopg'):
                raise ApplicationStateUnavailableError('应用状态库不可用') from exc
            raise

    def create_or_get(self, principal, *, idempotency_key=None, reason_code, route, metric=None):
        if not isinstance(reason_code, str) or reason_code not in ALLOWED_REASON_CODES:
            raise ValueError('invalid HITL route or reason')
        if not isinstance(route, str) or route not in ALLOWED_ROUTES:
            raise ValueError('invalid HITL route or reason')
        safe_metric = validate_hitl_metric_input(principal, metric)
        key = normalize_idempotency_key(idempotency_key) or 'auto:' + uuid.uuid4().hex
        content_hash = hitl_content_sha256(reason_code, route, safe_metric)
        now = datetime.now(timezone.utc)
        case_id = 'hitl_' + uuid.uuid4().hex

        def _tx(db):
            inserted = db.execute(
                """INSERT INTO app_state.hitl_cases
                   (case_id, owner, operation, idempotency_key, content_sha256, status,
                    reason_code, route, metric, created_at, updated_at)
                   VALUES (%s,%s,'open_case',%s,%s,'pending',%s,%s,%s,%s,%s)
                   ON CONFLICT (owner, operation, idempotency_key) DO NOTHING RETURNING *""",
                (case_id, principal.user_id, key, content_hash, reason_code, route, safe_metric, now, now),
            ).fetchone()
            if inserted is not None:
                db.execute(
                    "INSERT INTO app_state.hitl_events VALUES (%s,1,'opened',%s)", (case_id, now),
                )
                return True, inserted
            existing = db.execute(
                """SELECT * FROM app_state.hitl_cases
                   WHERE owner=%s AND operation='open_case' AND idempotency_key=%s""",
                (principal.user_id, key),
            ).fetchone()
            return False, existing

        created, row = self._run_hitl_db(_tx)
        if created:
            return self._public_case(row), False
        if row is None:
            raise HITLRecordCorruptedError('人工介入记录元数据已损坏')
        return verify_existing_hitl_replay(row, principal, content_hash), True

    def get_case(self, case_id, principal):
        if not isinstance(case_id, str) or not case_id.strip():
            return None
        row = self._run_hitl_db(
            lambda db: db.execute(
                'SELECT * FROM app_state.hitl_cases WHERE case_id=%s', (case_id.strip(),),
            ).fetchone()
        )
        if row is None:
            return None
        return authorize_hitl_case_row(row, principal)

    @staticmethod
    def _public_case(row):
        return {name: row[name] for name in (
            'case_id', 'status', 'reason_code', 'route', 'metric', 'owner',
            'created_at', 'updated_at',
        )}
