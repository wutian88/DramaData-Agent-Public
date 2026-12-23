"""Authenticated API. Warehouse reads are always published snapshot reads."""
import ipaddress
import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager,contextmanager,closing
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, ConfigDict, Field

from agent.question_service import QueryCapacity, build_question_service
from agent.auth import IdentitySource, allowed_metric, authenticate, policy_version
from agent import observability as obs
from agent.application_state import ApplicationStateUnavailableError, PgApplicationState
from agent.engine import ask
from agent.hitl import HITLRecordCorruptedError, HITLStore, normalize_idempotency_key
from agent.llm.budget import is_live_allowed
from agent.session_auth import SESSION_CONTEXT_FORBIDDEN_CODE
from agent.trace_auth import (
    TraceAuthError,
    TraceCorruptedError,
    authorize_trace_record,
    extract_trace_metrics,
    format_archive_summary,
)
from agent.workflows import default_registry
from metrics.catalog import catalog
from warehouse.engine import Warehouse


class AskRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(default=None, max_length=128)


OPS_DEFAULT_HOSTS = frozenset({'127.0.0.1', '::1'})


def _is_loopback(host):
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(addr, 'ipv4_mapped', None)
    return mapped.is_loopback if mapped is not None else addr.is_loopback


def create_app(root=None, storage=None, *, warehouse=None, routing_enabled=None, knowledge_retriever=None, workflow_registry=None, application_state=None, ops_allowed_hosts=None, pair_runtime=None):
    identity_source=IdentitySource()  # Fail at startup, never disguise broken config as bad user credentials.
    ops_hosts = frozenset(ops_allowed_hosts) if ops_allowed_hosts is not None else OPS_DEFAULT_HOSTS
    root = Path(root or os.getenv('WAREHOUSE_ROOT', os.getenv('DATA_ROOT', 'data/warehouse')))
    root.mkdir(parents=True, exist_ok=True)
    warehouse = warehouse if warehouse is not None else Warehouse(root, storage=storage or os.getenv('STORAGE', 'hdfs'))
    state_path = root / 'service.sqlite'
    dsn = os.getenv('STAGE2_APP_DSN')
    sqlite_rollback = os.getenv('STAGE2_SQLITE_ROLLBACK', '0') == '1'
    if sqlite_rollback and (application_state is not None or dsn):
        raise ValueError('SQLite rollback requires the PostgreSQL application store to be disabled')
    managed_state = application_state is None and bool(dsn)
    if managed_state:
        application_state = PgApplicationState(dsn)
    hitl_store = application_state if application_state is not None else HITLStore(state_path)
    registry = workflow_registry or default_registry(
        comparison=os.getenv('AGENT_COMPARISON_WORKFLOWS') == '1'
        and getattr(warehouse, 'storage', None) == 'local'
    )

    def _routing_active():
        if routing_enabled is not None:
            return bool(routing_enabled)
        return os.getenv('AGENT_ROUTING_ENABLED', '0').strip().casefold() in {'1', 'true', 'yes', 'on'}
    capacity_limit = int(os.getenv('MAX_CONCURRENT_QUERIES', '1' if warehouse.storage == 'hdfs' else '4'))
    if not 1 <= capacity_limit <= 16:
        raise ValueError('MAX_CONCURRENT_QUERIES must be in [1, 16]')
    capacity = QueryCapacity(capacity_limit, int(os.getenv('QUERY_QUEUE_WAIT_MS', '0')))
    prewarmed_knowledge = False
    @asynccontextmanager
    async def lifespan(_app):
        nonlocal prewarmed_knowledge
        if knowledge_retriever is None:
            pw = os.getenv('KNOWLEDGE_PREWARM', '')
            should_prewarm = pw.strip().casefold() in {'1', 'true', 'yes', 'on'}
            if should_prewarm:
                try:
                    from agent.knowledge.service import configured_service
                    configured_service()
                    prewarmed_knowledge = True
                except Exception as exc:
                    obs.log_event('knowledge.prewarm_failed', error_type=type(exc).__name__)
        try:
            yield
        finally:
            if prewarmed_knowledge:
                try:
                    from agent.knowledge.service import close_configured_service
                    close_configured_service()
                except Exception:
                    pass
                prewarmed_knowledge = False
            if managed_state:
                application_state.close()

    app = FastAPI(title='DramaData Agent', version='0.1.0', lifespan=lifespan)

    def _error_response(request, status, detail, headers=None):
        rid = getattr(request.state, 'request_id', None) or obs.current_request_id()
        body = {'detail': detail, 'error_code': obs.error_code_for(status, detail), 'request_id': rid}
        tid = getattr(request.state, 'trace_id', None)
        if tid and body['error_code'] != SESSION_CONTEXT_FORBIDDEN_CODE:
            body['trace_id'] = tid
        request.state.error_code = body['error_code']
        response = JSONResponse(jsonable_encoder(body), status_code=status, headers=headers)
        if rid:
            response.headers['X-Request-ID'] = rid
        return response

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request, exc):
        return _error_response(request, exc.status_code, exc.detail, getattr(exc, 'headers', None))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request, exc):
        # Keep FastAPI's list detail shape, but never echo submitted input values.
        detail = [{k: v for k, v in item.items() if k in ('type', 'loc', 'msg')} for item in exc.errors()]
        return _error_response(request, 422, detail)

    @app.middleware('http')
    async def _request_context(request, call_next):
        rid = obs.new_request_id()  # server generated; client supplied IDs are never trusted
        token = obs.bind_request_id(rid)
        request.state.request_id = rid
        started = time.perf_counter()
        status = 500
        try:
            try:
                response = await call_next(request)
            except Exception as exc:  # unhandled: generic body, exception type only in logs
                obs.log_event('http.unhandled_exception', error_type=type(exc).__name__,
                              trace_id=getattr(request.state, 'trace_id', None))
                response = _error_response(request, 500, '服务内部错误')
            status = response.status_code
            response.headers['X-Request-ID'] = rid
            return response
        finally:
            try:
                elapsed = time.perf_counter() - started
                route = request.scope.get('route')
                template = getattr(route, 'path', None) or '__unmatched__'
                obs.record_http(template, request.method, status, elapsed)
                obs.log_event('http.request', method=request.method, route=template, status=status,
                              duration_ms=round(elapsed * 1000, 2),
                              error_code=getattr(request.state, 'error_code', None),
                              trace_id=getattr(request.state, 'trace_id', None))
            except Exception:
                pass
            finally:
                obs.reset_request_id(token)

    @contextmanager
    def state():
        with closing(sqlite3.connect(state_path, timeout=10)) as con:
            con.row_factory = sqlite3.Row
            if application_state is None:
                con.execute('PRAGMA synchronous=NORMAL')
            with con:
                yield con

    if application_state is None:
        with state() as con:
            con.execute('PRAGMA journal_mode=WAL')
            con.executescript('''
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, owner TEXT NOT NULL,
              plan TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS traces(id TEXT PRIMARY KEY, owner TEXT NOT NULL,
              payload TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS traces_owner_recent ON traces(owner, created DESC, id DESC);
            ''')

    handle_question = build_question_service(
        state=state, application_state=application_state, warehouse=warehouse,
        routing_active=_routing_active, registry=registry, knowledge_retriever=knowledge_retriever,
        hitl_store=hitl_store, sqlite_rollback=sqlite_rollback, capacity=capacity,
        ask=lambda *args, **kwargs: ask(*args, **kwargs),
    )

    def principal(authorization: str | None = Header(default=None)):
        if not authorization or not authorization.startswith('Bearer '):
            raise HTTPException(401, '需要有效的 API 凭证')
        identities = identity_source.current()
        if not identity_source.healthy:
            raise HTTPException(503, '认证配置不可用')
        try:
            return authenticate(authorization[7:],identities)
        except ValueError:
            raise HTTPException(401, '凭证无效') from None

    @app.get('/ops/metrics', include_in_schema=False)
    def ops_metrics(request: Request):
        # Loopback-only ops scrape; contains no business data or identifiers.
        host = request.client.host if request.client else None
        if not (host in ops_hosts or (ops_allowed_hosts is None and _is_loopback(host))):
            raise HTTPException(403, '仅允许本机运维采集')
        return PlainTextResponse(obs.REGISTRY.render(), media_type='text/plain; version=0.0.4')

    def pair_enabled():
        return (warehouse.storage == "local" and not sqlite_rollback and
                (pair_runtime is not None or
                 (os.getenv("AGENT_PAIR_API") == "1" and os.getenv("LLM_MODE", "mock") == "mock"
                  and os.getenv("KNOWLEDGE_EMBEDDING") == "fake" and not is_live_allowed())))

    @app.post('/compare')
    def compare_question(request: Request, body: AskRequest, user=Depends(principal)):
        from agent.pair_route import compare
        if not pair_enabled():
            raise HTTPException(404, "未启用双指标规划")
        if body.idempotency_key is not None or request.headers.get("Idempotency-Key") is not None:
            raise HTTPException(422, "该入口不支持幂等重放")
        return handle_question(
            body.question, user, session_id=body.session_id, idem_key=None,
            set_trace_id=lambda tid: setattr(request.state, 'trace_id', tid),
            pair_handler=lambda previous: compare(body.question, user, warehouse, pair_runtime, capacity,
                                         lambda: principal(request.headers.get("authorization")), previous),
        )

    @app.get('/health')
    def health():
        return {'service': 'DramaData Agent', 'mode': os.getenv('LLM_MODE', 'mock'),
                'pair_api': pair_enabled(), 'live_allowed': is_live_allowed(),
                'warehouse': warehouse.status(), 'synthetic_data': True, 'max_concurrent_queries': capacity_limit}

    @app.get('/metrics')
    def metrics(user=Depends(principal)):
        entries = catalog() if callable(catalog) else catalog
        values = entries.values() if isinstance(entries, dict) else entries
        return [entry for entry in values if allowed_metric(user, entry['name'])]

    @app.post('/ask')
    def question(
        request: Request,
        body: AskRequest,
        user=Depends(principal),
        idempotency_key_header: str | None = Header(default=None, alias='Idempotency-Key'),
    ):
        if not body.question.strip():
            raise HTTPException(422, '问题不能为空')
        try:
            body_key = normalize_idempotency_key(body.idempotency_key)
            header_key = normalize_idempotency_key(idempotency_key_header)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if body_key is not None and header_key is not None and body_key != header_key:
            raise HTTPException(422, '幂等键冲突')
        idem_key = body_key if body_key is not None else header_key

        return handle_question(
            body.question, user, session_id=body.session_id, idem_key=idem_key,
            set_trace_id=lambda tid: setattr(request.state, 'trace_id', tid),
        )

    def historical_trace(trace_id, user):
        if not state_path.is_file():
            raise HTTPException(404, 'Trace 不存在')
        try:
            with closing(sqlite3.connect(state_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as con:
                con.row_factory = sqlite3.Row
                row = con.execute('SELECT owner, payload, created FROM traces WHERE id=?', (trace_id,)).fetchone()
            if not row:
                raise HTTPException(404, 'Trace 不存在')
            result, metrics = authorize_trace_record(
                row, user, require_owner_only=True, allowed_metric_fn=allowed_metric
            )
            return format_archive_summary(trace_id, row['created'], result, metrics)
        except TraceAuthError as exc:
            raise HTTPException(403, str(exc)) from None
        except (sqlite3.Error, ValueError, TypeError, AttributeError, TraceCorruptedError):
            raise HTTPException(503, '历史 Trace 不可用') from None

    def visible_now(payload, user):
        if not isinstance(payload, dict):
            return False
        try:
            metrics = extract_trace_metrics(payload)
        except TraceAuthError:
            return False
        return all(allowed_metric(user, name) for name in metrics)

    @app.get('/history')
    def history(user=Depends(principal)):
        # Records predating the role stamp cannot be safely listed.
        if sqlite_rollback:
            return []
        try:
            if application_state is None:
                with state() as con:
                    rows = con.execute(
                        'SELECT id, created, payload AS result FROM traces WHERE owner=? '
                        'ORDER BY created DESC, id DESC LIMIT 60', (user.user_id,),
                    ).fetchall()
            else:
                rows = application_state.recent_traces(user.user_id)
            scope = [user.role, policy_version()]
            items = []
            for row in rows:
                payload = row['result']
                if isinstance(payload, str):
                    payload = json.loads(payload)
                if isinstance(payload, dict) and 'result' in payload and 'policy_version' in payload:
                    if payload.get('policy_version') != scope[1]:
                        continue
                    payload = payload.get('result')
                if not isinstance(payload, dict) or payload.get('_history_scope') != scope:
                    continue
                if not payload.get('session_id') or not visible_now(payload, user):
                    continue
                items.append(dict(trace_id=row['id'], session_id=payload['session_id'],
                                  created=row['created'], metric=payload.get('metric'),
                                  behavior=payload.get('behavior')))
            return items
        except Exception:
            raise HTTPException(503, '会话历史暂不可用') from None

    @app.get('/trace/{trace_id}')
    def trace(trace_id: str, user=Depends(principal)):
        if sqlite_rollback:
            return historical_trace(trace_id, user)
        if application_state is None:
            with state() as con:
                row = con.execute('SELECT * FROM traces WHERE id=?', (trace_id,)).fetchone()
        else:
            try:
                row = application_state.get_trace(trace_id)
            except Exception:
                raise HTTPException(503, '应用状态库不可用') from None
            if not row:
                return historical_trace(trace_id, user)
        if not row:
            raise HTTPException(404, 'Trace 不存在')
        try:
            result, _ = authorize_trace_record(
                row, user, require_owner_only=False, allowed_metric_fn=allowed_metric
            )
            return result
        except TraceAuthError as exc:
            raise HTTPException(403, str(exc)) from None
        except TraceCorruptedError:
            raise HTTPException(503, '应用状态库不可用') from None

    @app.get('/hitl/{case_id}')
    def hitl_case(case_id: str, user=Depends(principal)):
        try:
            record = hitl_store.get_case(case_id, user)
        except PermissionError:
            raise HTTPException(403, '无权访问该人工介入记录') from None
        except (HITLRecordCorruptedError, ApplicationStateUnavailableError, sqlite3.Error, OSError):
            raise HTTPException(503, '应用状态库不可用') from None
        if record is None:
            raise HTTPException(404, '人工介入记录不存在')
        return record

    app.state.warehouse = warehouse
    app.state.hitl_store = hitl_store
    app.state.workflow_registry = registry
    return app
