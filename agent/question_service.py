"""Question execution, session ownership and trace persistence for /ask."""
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from agent import observability as obs
from agent.application_state import ApplicationStateUnavailableError, PgApplicationState, SessionBusy
from agent.auth import policy_version
from agent.engine import execute_planned_metric, is_direct_sql, plan_live_question
from agent.hitl import HITLRecordCorruptedError, IdempotencyConflictError
from agent.knowledge.answer import explain
from agent.planner import knowledge_intent
from agent.router import route_ask
from agent.session_auth import (
    SESSION_CONTEXT_FORBIDDEN_MESSAGE,
    SessionContextForbiddenError,
    validate_session_context,
)
from agent.trace_auth import wrap_trace_envelope


class QueryCapacity:
    """One waiting place per execution slot. A zero wait preserves immediate rejection."""

    def __init__(self, limit, wait_ms=0):
        if not 0 <= wait_ms <= 200:
            raise ValueError('QUERY_QUEUE_WAIT_MS must be in [0, 200]')
        self._slots = threading.BoundedSemaphore(limit)
        self._waiting = threading.BoundedSemaphore(limit)
        self._timeout = wait_ms / 1000

    def acquire(self):
        if self._slots.acquire(blocking=False):
            return True
        if not self._timeout or not self._waiting.acquire(blocking=False):
            return False
        try:
            return self._slots.acquire(timeout=self._timeout)
        finally:
            self._waiting.release()

    def release(self):
        self._slots.release()


class ActiveSessions:
    """Process-local exclusion. PostgreSQL begin still arbitrates across workers."""

    def __init__(self):
        self._guard = threading.Lock()
        self._active = set()

    @contextmanager
    def claim(self, sid):
        with self._guard:
            if sid in self._active:
                raise HTTPException(409, '同一会话已有请求正在处理')
            self._active.add(sid)
        try:
            yield
        finally:
            with self._guard:
                self._active.remove(sid)


def build_question_service(*, state, application_state, warehouse, routing_active, registry,
                           knowledge_retriever, hitl_store, sqlite_rollback, capacity, ask):
    sessions = ActiveSessions()
    state_backend = 'postgres' if application_state is not None else 'sqlite'

    def ensure_legacy_session(sid, owner, now):
        if application_state is None:
            with state() as con:
                con.execute('INSERT OR IGNORE INTO sessions VALUES (?,?,?,?)', (sid, owner, '{}', now))

    def handle(question, user, *, session_id, idem_key, set_trace_id, pair_handler=None):
        sid = session_id or uuid.uuid4().hex
        now = time.time()
        if application_state is None:
            with state() as con:
                row = con.execute('SELECT * FROM sessions WHERE id=?', (sid,)).fetchone()
        else:
            try:
                row = application_state.get_session(sid)
            except Exception:
                raise HTTPException(503, '应用状态库不可用') from None
        if row and row['owner'] != user.user_id:
            raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE)
        if session_id and not row:
            detail = '会话不存在或旧会话不支持续问' if application_state is not None else '会话不存在'
            raise HTTPException(404, detail)
        if row and now - row['updated'] > 86400:
            raise HTTPException(410, '会话已过期，请新建会话')
        # E2_2C_design_v2.md Insertion Point 1a: validate session context before lock, DB write, retrieval, or LLM.
        if row:
            if application_state is not None:
                raw_plan = row['plan']
            else:
                try:
                    raw_plan = json.loads(row['plan'])
                except (ValueError, TypeError):
                    raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE) from None
            try:
                previous = validate_session_context(raw_plan, user)
            except SessionContextForbiddenError:
                raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE) from None
        else:
            previous = {}
        with sessions.claim(sid):
            return execute(question, user, sid, now, previous, idem_key, set_trace_id, pair_handler)

    def execute(question, user, sid, now, previous, idem_key, set_trace_id, pair_handler):
        tid = uuid.uuid4().hex
        set_trace_id(tid)
        started = time.monotonic()
        mode = os.getenv('LLM_MODE', 'mock')
        acquired = False
        running = False
        # persistence: not_started | persisted | failed_persisted | unknown | not_persisted
        outcome = {'persistence': 'not_started', 'status': None}

        @obs.timed_stage("persistence")
        def write(operation, fn):
            try:
                result_ = fn()
            except SessionBusy:
                obs.record_state_write(state_backend, operation, 'conflict')
                raise
            except Exception:
                obs.record_state_write(state_backend, operation, 'error')
                raise
            obs.record_state_write(state_backend, operation, 'ok')
            return result_

        try:
            request_policy = policy_version()
            if application_state is not None:
                claimed_plan = write('begin', lambda: application_state.begin(tid, sid, user.user_id, now))
                running = True
                # E2_2C_design_v2.md Insertion Point 1b: re-verify owner and session context after PG transaction start.
                session_row = application_state.get_session(sid)
                if not isinstance(session_row, dict) or session_row.get('owner') != user.user_id:
                    raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE)
                raw_pg_plan = session_row.get('plan') if claimed_plan is None else claimed_plan
                try:
                    previous = validate_session_context(raw_pg_plan, user, current_policy_version=request_policy)
                except SessionContextForbiddenError:
                    raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE) from None
            if not pair_handler and not warehouse.current_batch():
                raise HTTPException(503, '暂无已发布数据，请先运行 pipeline')
            if pair_handler:
                result, batch = pair_handler(previous)
                ensure_legacy_session(sid, user.user_id, now)
                result['reference']['trace_id'] = tid
            elif routing_active():
                ensure_legacy_session(sid, user.user_id, now)
                try:
                    result, batch = route_ask(
                        question,
                        user,
                        warehouse,
                        session=previous,
                        knowledge_retriever=knowledge_retriever,
                        workflow_registry=registry,
                        hitl_store=hitl_store,
                        hitl_accepting=not sqlite_rollback,
                        idempotency_key=idem_key,
                        acquire_capacity=capacity.acquire,
                        release_capacity=capacity.release,
                        mode=mode,
                    )
                except SessionContextForbiddenError:
                    raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE) from None
                except IdempotencyConflictError:
                    raise HTTPException(409, '同一幂等键已用于不同工单内容') from None
                except PermissionError:
                    raise HTTPException(403, '无权访问该人工介入记录') from None
                except (HITLRecordCorruptedError, ApplicationStateUnavailableError):
                    raise HTTPException(503, '应用状态库不可用') from None
            elif mode == 'live':
                # Two-phase resource handling: do not hold global warehouse capacity or a snapshot during LLM I/O.
                if not is_direct_sql(question) and knowledge_intent(question):
                    # E2_2C_design_v2.md Insertion Point 1c: block unauthorized session before explain()/RAG.
                    try:
                        validate_session_context(previous, user, current_policy_version=request_policy)
                    except SessionContextForbiddenError:
                        raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE) from None
                    ensure_legacy_session(sid, user.user_id, now)
                    result = explain(question, user, retriever=knowledge_retriever)
                    batch = warehouse.current_batch()
                else:
                    asof = warehouse.status().get('data_as_of')
                    try:
                        planned = plan_live_question(question, user, asof, session=previous, allow_direct_sql=False)
                    except SessionContextForbiddenError:
                        raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE) from None
                    evidence_box = {}
                    ev_thread = None
                    prefetch_alive = False
                    if planned['status'] == 'terminal':
                        ensure_legacy_session(sid, user.user_id, now)
                        result = planned['result']
                        batch = warehouse.current_batch()
                        evidence = None
                    else:
                        acquired = capacity.acquire()
                        if not acquired:
                            raise HTTPException(429, '并发名额已满')
                        ensure_legacy_session(sid, user.user_id, now)
                        planned_metric = planned.get('metric')
                        if planned_metric:
                            parent_rid = obs.current_request_id()
                            def _prefetch_evidence():
                                tok = obs.bind_request_id(parent_rid) if parent_rid else None
                                try:
                                    evidence_box['res'] = explain(planned_metric, user, retriever=knowledge_retriever)
                                except Exception as exc:
                                    evidence_box['err'] = exc
                                finally:
                                    if tok is not None:
                                        obs.reset_request_id(tok)
                            ev_thread = threading.Thread(target=_prefetch_evidence, daemon=True)
                            ev_thread.start()
                        try:
                            with warehouse.read_snapshot() as snapshot:
                                result = execute_planned_metric(planned, user, snapshot, variant='C')
                                batch = snapshot.current_batch()
                        finally:
                            if acquired:
                                capacity.release()
                                acquired = False
                        if ev_thread is not None:
                            ev_thread.join(timeout=10.0)
                            prefetch_alive = ev_thread.is_alive()
                            if prefetch_alive and obs.current_request_id():
                                obs.log_event('ask.knowledge_prefetch', outcome='timeout')
                        if 'err' in evidence_box and obs.current_request_id():
                            obs.log_event('ask.knowledge_prefetch', outcome='error',
                                          error_type=type(evidence_box['err']).__name__)
                        evidence = (
                            evidence_box.get('res')
                            if result['behavior'] == 'answer' and result.get('metric') == planned_metric
                            else None
                        )
                    result['citations'] = []
                    if result['behavior'] == 'answer':
                        if acquired:
                            capacity.release()
                            acquired = False
                        if evidence is None and 'err' not in evidence_box and not prefetch_alive:
                            evidence = explain(result['metric'], user, retriever=knowledge_retriever)
                        attached = isinstance(evidence, dict) and evidence.get('behavior') == 'answer'
                        if attached:
                            result['citations'] = evidence['citations']
                        reason_code = next(
                            (x.get('reason_code') for x in reversed((evidence or {}).get('trace') or []) if isinstance(x, dict) and x.get('reason_code')),
                            'PREFETCH_ERROR' if 'err' in evidence_box else ('PREFETCH_TIMEOUT' if prefetch_alive else None),
                        )
                        if obs.current_request_id():
                            obs.log_event(
                                'ask.knowledge_citation',
                                attached=bool(attached),
                                citation_count=len(result['citations']),
                                reason_code=reason_code,
                            )
            else:
                acquired = capacity.acquire()
                if not acquired:
                    raise HTTPException(429, '并发名额已满')
                ensure_legacy_session(sid, user.user_id, now)
                with warehouse.read_snapshot() as snapshot:
                    try:
                        result = ask(question, user, snapshot, session=previous,
                                     mode=mode, allow_direct_sql=False,
                                     knowledge_retriever=knowledge_retriever)
                    except SessionContextForbiddenError:
                        raise HTTPException(403, SESSION_CONTEXT_FORBIDDEN_MESSAGE) from None
                    batch = snapshot.current_batch()
            result.update(session_id=sid, trace_id=tid, published_batch=batch)
            result['elapsed_ms'] = round((time.monotonic() - started) * 1000, 2)
            encoded = jsonable_encoder(result)
            if policy_version() != request_policy:
                raise HTTPException(403, '授权版本已变化，请重新请求')
            # Keep the access stamp in storage only. No additional raw question text.
            persisted = dict(encoded, _history_scope=[user.role, request_policy])
            if application_state is not None:
                status = {'answer': 'succeeded', 'clarify': 'clarified', 'refuse': 'refused',
                          'hitl': 'succeeded'}.get(result.get('behavior'), 'failed')
                if result.get('partial'):
                    status = 'partial_success'
                finish_kwargs = {
                    'status': status,
                    'plan': encoded.get('plan', {}) if result.get('behavior') == 'answer' else None,
                }
                if isinstance(application_state, PgApplicationState):
                    finish_kwargs['expected_policy_version'] = request_policy
                try:
                    write('finish', lambda: application_state.finish(
                        tid, sid, user.user_id, persisted, **finish_kwargs
                    ))
                except Exception:
                    running = False
                    outcome['persistence'] = 'unknown'
                    raise HTTPException(503, '请求结果的持久化状态未知') from None
                outcome.update(persistence='persisted', status=status)
                return encoded

            def sqlite_success():
                envelope = wrap_trace_envelope(persisted, request_policy)
                with state() as con:
                    con.execute('INSERT INTO traces VALUES(?,?,?,?)',
                                (tid, user.user_id, json.dumps(envelope, ensure_ascii=False), now))
                    if result.get('behavior') == 'answer':
                        con.execute('UPDATE sessions SET plan=?,updated=? WHERE id=?',
                                    (json.dumps(jsonable_encoder(result.get('plan', {}))), now, sid))
            write('finish', sqlite_success)
            outcome.update(persistence='persisted', status=result.get('behavior'))
            return encoded
        except SessionBusy:
            outcome['persistence'] = 'not_persisted'
            raise HTTPException(409, '同一会话已有请求正在处理') from None
        except HTTPException as exc:
            if running:
                try:
                    write('finish', lambda: application_state.finish(
                        tid, sid, user.user_id, {'error': 'request_failed'}, status='failed'))
                except Exception:
                    outcome['persistence'] = 'unknown'
                    raise HTTPException(503, '请求结果的持久化状态未知') from None
                outcome.update(persistence='failed_persisted', status='failed')
            elif outcome['persistence'] == 'not_started':
                outcome['persistence'] = 'not_persisted'
            raise
        except Exception as exc:
            if application_state is not None:
                if running:
                    try:
                        write('finish', lambda: application_state.finish(
                            tid, sid, user.user_id, {'error': type(exc).__name__}, status='failed',
                        ))
                    except Exception:
                        outcome['persistence'] = 'unknown'
                        raise HTTPException(503, '请求结果的持久化状态未知') from None
                    outcome.update(persistence='failed_persisted', status='failed')
                else:
                    outcome['persistence'] = 'not_persisted'
                raise HTTPException(503, '应用状态库不可用或请求执行失败') from None
            # Persist category only, never credentials/provider response/SQL data in errors.
            def sqlite_failure():
                with state() as con:
                    con.execute('INSERT INTO traces VALUES(?,?,?,?)',
                                (tid, user.user_id, json.dumps({'error': type(exc).__name__}), now))
            try:
                write('finish', sqlite_failure)
            except Exception:
                outcome['persistence'] = 'unknown'
                raise HTTPException(503, '请求结果的持久化状态未知') from None
            outcome.update(persistence='failed_persisted', status='failed')
            raise HTTPException(503, {'message': '请求未完成，请检查受权 trace 和服务状态', 'trace_id': tid}) from None
        finally:
            if acquired:
                capacity.release()
            # Assigning trace_id is not evidence of a write; persistence is logged separately.
            try:
                obs.record_question(state_backend, outcome['persistence'], time.monotonic() - started)
                obs.log_event('ask.trace', trace_id=tid, backend=state_backend,
                              persistence=outcome['persistence'], result_status=outcome['status'])
            except Exception:
                pass

    return handle
