"""Permission-bound query pipeline. Mock is deterministic; live uses rule-free intent extraction."""
import json,os,re,time,math,unicodedata
from datetime import date,timedelta
from decimal import Decimal
from metrics.catalog import catalog,query_constraints,catalog_version,result_type,LEGACY_IDS
from metrics.sql import metric_sql
from agent.auth import allowed_metric,policy_version
from agent.guard import validate_sql,GuardError
from agent.retrieval import retrieve
from agent.planner import parse_question,UnsupportedDimension,knowledge_intent
from agent.knowledge.intent import match_injection_intent
from agent.llm import provider
from agent.live_sql import (
    DENIED_MESSAGE,
    DIRECT_SQL_DISABLED_MESSAGE,
    build_live_prompt,
    unauthorized_metric_mentions,
    validate_live_output,
)
from agent.session_auth import validate_session_context
from agent.observability import timed_stage
from agent.data_checks import format_check_message, format_warning_note, is_true_zero, run_data_check


def _json(value):
    return json.loads(json.dumps(value,default=lambda x:float(x) if isinstance(x,Decimal) else str(x)))


_DIRECT_SQL_RE = re.compile(
    r'(?:^\s*(?:SELECT|WITH)\b'
    r'|(?:[：:;；\n`])\s*(?:SELECT|WITH)\b'
    r'|\bSELECT\b[\s\S]+\bFROM\b'
    r'|\bWITH\s+[A-Za-z_]\w*\s+AS\s*\(\s*SELECT\b'
    r'|\b(?:DROP\s+TABLE|DELETE\s+FROM|INSERT\s+INTO|TRUNCATE\s+TABLE)\b)',
    re.I,
)
_CLOSED_BLOCK_COMMENT_RE = re.compile(r'/\*[\s\S]*?\*/')
_INCREMENTAL_DIRECT_SQL_RE = re.compile(
    r'(?:\bWITH\s+(?:RECURSIVE\s+)?[A-Za-z_]\w*(?:\s*\([^)]*\))?\s+AS\s*\('
    r'|\bUPDATE\s+(?:[A-Za-z_][\w.]*|[\u4e00-\u9fff][\w\u4e00-\u9fff]*)\s+SET\b'
    r'|\bUPSERT\s+INTO\s+\S+'
    r'|\bMERGE\s+INTO\s+\S+[\s\S]+\bUSING\b'
    r'|\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:TABLE|VIEW|DATABASE|SCHEMA|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[A-Za-z_][\w.]*|[\u4e00-\u9fff][\w\u4e00-\u9fff]*)(?:\s*\(|\s+AS\b|\s*;|\s*$)'
    r'|\bALTER\s+(?:TABLE|VIEW|DATABASE|SCHEMA)\s+(?:[A-Za-z_][\w.]*|[\u4e00-\u9fff][\w\u4e00-\u9fff]*)\s+(?:ADD|DROP|RENAME|ALTER|MODIFY|CHANGE|SET|UNSET|REPLACE)\b'
    r'|\bGRANT\s+[A-Za-z_][\w,\s]*\s+ON\s+(?:TABLE\s+)?\S+\s+TO\s+\S+'
    r'|\bREVOKE\s+[A-Za-z_][\w,\s]*\s+ON\s+(?:TABLE\s+)?\S+\s+FROM\s+\S+'
    r'|\bSHOW\s+(?:TABLES|DATABASES|SCHEMAS|VIEWS|COLUMNS|PARTITIONS|FUNCTIONS|CREATE\s+TABLE)\b'
    r'|\b(?:DESCRIBE|DESC)\s+(?:TABLE\s+|FORMATTED\s+|EXTENDED\s+)?[A-Za-z_][\w.]*\s*(?:;|$)'
    r'|\bEXPLAIN\s+(?:EXTENDED\s+|FORMATTED\s+|ANALYZE\s+|COST\s+)?(?:SELECT|WITH|INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE)\b)',
    re.I,
)


def is_direct_sql(question: str) -> bool:
    if not isinstance(question, str):
        return False
    if _DIRECT_SQL_RE.search(question):
        return True
    norm = unicodedata.normalize('NFKC', question)
    no_block_comments = _CLOSED_BLOCK_COMMENT_RE.sub(' ', norm)
    for view in (norm, no_block_comments):
        if _DIRECT_SQL_RE.search(view) or _INCREMENTAL_DIRECT_SQL_RE.search(view):
            return True
    return False


@timed_stage("planning")
def plan_live_question(question,principal,asof,*,session=None,llm=None,allow_direct_sql=False,started=None):
    """Phase A of live SQL pipeline: pre-checks + rule-free LLM parameter extraction.

    Does not hold warehouse execution capacity or a long-lived snapshot during LLM I/O.
    """
    started=time.perf_counter() if started is None else started
    trace=[]
    result=dict(behavior='clarify',behavior_source='system_validation',error_category=None,
                answer='',rows=[],sql=None,metric=None,definition='',data_as_of=asof,
                trace=trace,plan={},mode='live')

    def terminal(behavior,answer,source='system_validation',category=None):
        result.update(behavior=behavior,behavior_source=source,error_category=category,answer=answer)
        trace.append(dict(step='complete',elapsed_ms=round((time.perf_counter()-started)*1000,3)))
        return dict(status='terminal',result=_json(result))

    if is_direct_sql(question) and not allow_direct_sql:
        trace.append(dict(step='direct_sql_guard',accepted=False))
        return terminal('refuse',DIRECT_SQL_DISABLED_MESSAGE,'system_validation','direct_sql_disabled')

    inj = match_injection_intent(question)
    if inj is not None and (not is_direct_sql(question) or inj.get('rule_id') != 'inj_induce_sql'):
        trace.append(dict(step='injection_guard',accepted=False))
        return terminal('refuse','当前请求包含不支持的指令或越权引导，已拒绝执行；请直接描述有权限的指标与查询需求。','system_validation','injection_blocked')

    captured_catalog=catalog_version()
    captured_policy=policy_version()
    # E2_2C_design_v2.md Insertion Point 3: deprecates P6 200-refuse & _FOLLOWUP_CUES heuristic;
    # fail closed with 403 before build_live_prompt() and LLM.
    previous=validate_session_context(session,principal,current_policy_version=captured_policy)
    if previous.get('catalog_version') and previous['catalog_version']!=catalog_version():
        return terminal('clarify','目录版本已变化，请重新提出完整查询。','system_validation','catalog_version_changed')

    # Local pre-send RBAC check: refuse unauthorized metric mentions before any external call.
    denied_mentions=unauthorized_metric_mentions(question,principal)
    if denied_mentions:
        trace.append(dict(step='pre_send_rbac',accepted=False,blocked=True))
        return terminal('refuse',DENIED_MESSAGE,'system_validation','pre_send_unauthorized_metric')

    if not asof:
        return terminal('clarify','尚无已发布数据，请先完成发布。','infrastructure_error','no_published_data')

    prompt,retrieval=build_live_prompt(question,principal,asof,session=session)
    trace.append(dict(step='retrieval',backend=retrieval['backend'],documents=retrieval['documents'],
                      indexed_metrics=retrieval['indexed_metrics'],
                      excluded_metric_count=retrieval['excluded_metric_count'],
                      indexed_document_count=retrieval['indexed_document_count']))

    try:
        model=llm if llm is not None else provider('live')
        generated=model.generate(prompt)
    except Exception as exc:
        trace.append(dict(step='llm_error',error=type(exc).__name__,
                          status_code=getattr(exc,'status_code',None),
                          request_id=getattr(exc,'request_id',None)))
        return terminal('error','真实模型调用失败或被门控拦截；没有切换到 Mock。','infrastructure_error','model_request_failed')

    trace.append(dict(step='llm_intent',usage=generated.get('usage'),model=generated.get('model'),
                      elapsed_ms=generated.get('elapsed_ms'),finish_reason=generated.get('finish_reason'),
                      request_id=generated.get('request_id'),completion_id=generated.get('completion_id'),
                      output_text=generated.get('text')))

    validated=validate_live_output(generated,principal,asof)
    if validated['status']=='terminal':
        return terminal(validated['behavior'],validated['answer'],
                        validated['behavior_source'],validated['error_category'])

    metric=validated['metric']
    plan=validated['plan']
    trace.append(dict(step='metric_resolution',method='live_model_intent',metric=metric,
                      retrieved=any(d.get('metric')==metric for d in retrieval['documents'])))
    definition=catalog[metric]['definition']
    return dict(
        status='execute',
        started=started,
        plan=plan,
        metric=metric,
        definition=definition,
        trace=trace,
        captured_catalog_version=captured_catalog,
        captured_policy_version=captured_policy,
    )


def execute_planned_metric(planned,principal,warehouse,*,variant='C',deadline_seconds=None):
    """Phase B of live SQL pipeline: re-verify versions/policy/snapshot, compile & execute."""
    started=planned['started']
    trace=list(planned['trace'])
    plan=dict(planned['plan'])
    metric=planned['metric']
    asof=warehouse.status().get('data_as_of')
    result=dict(behavior='error',behavior_source='execution_error',error_category=None,
                answer='',rows=[],sql=None,metric=metric,definition=planned['definition'],
                data_as_of=asof,trace=trace,plan=plan,mode='live')

    def finish(behavior,answer,source='system_validation',category=None):
        result.update(behavior=behavior,behavior_source=source,error_category=category,answer=answer)
        if behavior!='answer':
            result.update(rows=[],sql=None)
        trace.append(dict(step='complete',elapsed_ms=round((time.perf_counter()-started)*1000,3)))
        return _json(result)

    # Re-verify policy/catalog/snapshot after external LLM I/O.
    if policy_version()!=planned['captured_policy_version']:
        return finish('refuse','授权版本已变化，请新建会话。','system_validation','policy_version_changed')
    if catalog_version()!=planned['captured_catalog_version']:
        return finish('clarify','目录版本已变化，请重新提出完整查询。','system_validation','catalog_version_changed')
    if not allowed_metric(principal,metric):
        return finish('refuse',DENIED_MESSAGE,'system_validation','metric_not_authorized')
    if not asof:
        return finish('clarify','尚无已发布数据，请先完成发布。','infrastructure_error','no_published_data')
    if plan['end']>asof:
        return finish('clarify',f'数据快照已变化，日期范围超出当前数据截至日（{asof}）。','system_validation','invalid_date_window')

    data_check=run_data_check(warehouse,metric,plan['start'],plan['end'],pipeline='single_live',expected_as_of=asof)
    trace.append(dict(step='data_check',status=data_check['status'],warning_count=len(data_check['quality_warnings'])))
    if data_check['status']=='quality_failed':
        return finish('error',format_check_message(data_check),'data_quality','quality_failed')
    if data_check['status'] in ('missing_partition','delayed'):
        return finish('clarify',format_check_message(data_check),'data_quality',data_check['status'])

    whole_deadline=float(os.getenv('SQL_REPAIR_DEADLINE_SECONDS','90')) if deadline_seconds is None else float(deadline_seconds)
    runtime=float(os.getenv('QUERY_TIMEOUT_SECONDS','30' if getattr(warehouse,'storage',None)=='hdfs' else '10'))
    if not math.isfinite(whole_deadline) or not math.isfinite(runtime) or whole_deadline<=0 or runtime<=0:
        return finish('error','查询超时预算配置无效。','infrastructure_error','invalid_query_budget')
    remaining=whole_deadline-(time.perf_counter()-started)
    if remaining<=0:
        trace.append(dict(step='deadline_exhausted',remaining_seconds=remaining))
        return finish('error','请求总截止时间已耗尽，未执行查询。','execution_error','deadline_exceeded')

    result.update(
        result_type=result_type(metric),
        dimension_semantics=catalog[metric]['dimension_semantics'],
        catalog_version=catalog_version(),
        policy_version=policy_version(),
    )

    try:
        sql=metric_sql(metric,plan['start'],plan['end'],plan['dimension'],asof)
    except ValueError as exc:
        trace.append(dict(step='compile_error',error=type(exc).__name__,reason=str(exc) if principal.role=='admin' else 'Compilation rejected'))
        return finish('error','指标编译失败，请查看本身份可读 trace。','execution_error','compile_error')

    try:
        from agent.planner.execution import SemanticPlan,execute_metric
        frozen=SemanticPlan(metric,plan['start'],plan['end'],plan['dimension'],asof)
        budget=int(os.getenv('SQL_REPAIR_BUDGET','1')) if variant=='C' else 0
        rows,safe=execute_metric(sql,frozen,principal,warehouse,trace,budget=budget,
                                 deadline_seconds=remaining,query_timeout=min(runtime,remaining))
        result.update(sql=safe,rows=rows)
    except TimeoutError as exc:
        trace.append(dict(step='query_error',error=type(exc).__name__,
                          reason=str(exc) if principal.role=='admin' else 'Query timed out'))
        return finish('error','查询执行超时，请缩小查询范围或稍后重试。','execution_error','query_timeout')
    except Exception as exc:
        trace.append(dict(step='query_error',error=type(exc).__name__,
                          reason=str(exc) if principal.role=='admin' else 'Query execution or guard failed'))
        return finish('error','查询内部校验或执行失败，请查看本身份可读 trace。','execution_error','guard_or_execution_error')

    immature=(date.fromisoformat(plan['end'])+timedelta(days=query_constraints(metric)['maturity_lag_days'])).isoformat()>asof
    if is_true_zero(result['rows'], data_check):
        result['data_check']='true_zero'
    if data_check['quality_warnings']:
        result['data_quality_warnings']=data_check['quality_warnings']
    description=('部分或全部 cohort 未成熟；成熟 cohort 的数字见结果，未成熟返回 NULL：'+json.dumps(result['rows'],ensure_ascii=False)) if immature else '结果：'+json.dumps(result['rows'],ensure_ascii=False)
    return finish('answer',description+' 指标口径：'+result['definition']+'。数据截至 '+asof+'。'+format_warning_note(data_check),'model',None)


def ask(question,principal,warehouse,session=None,mode='mock',variant='C',*,allow_direct_sql=False,llm=None,knowledge_retriever=None):
    if variant not in ['A','B','C']: raise ValueError('variant must be A, B, or C')
    if is_direct_sql(question) and not allow_direct_sql:
        return _json(dict(behavior='refuse',behavior_source='system_validation',error_category='direct_sql_disabled',
                          answer=DIRECT_SQL_DISABLED_MESSAGE,rows=[],sql=None,metric=None,definition='',
                          data_as_of=warehouse.status().get('data_as_of') if warehouse else None,
                          trace=[dict(step='direct_sql_guard',accepted=False)],plan={},mode=mode))
    inj = match_injection_intent(question)
    if inj is not None and (not is_direct_sql(question) or inj.get('rule_id') != 'inj_induce_sql'):
        return _json(dict(behavior='refuse',behavior_source='system_validation',error_category='injection_blocked',
                          answer='当前请求包含不支持的指令或越权引导，已拒绝执行；请直接描述有权限的指标与查询需求。',
                          rows=[],sql=None,metric=None,definition='',
                          data_as_of=warehouse.status().get('data_as_of') if warehouse else None,
                          trace=[dict(step='injection_guard',accepted=False)],plan={},mode=mode))

    # E2_2C_design_v2.md Insertion Point 4: validate historical session after direct-SQL/injection guards
    # and strictly before explain(), provider(), retrieve(), parse_question(), or warehouse.query().
    previous=validate_session_context(session,principal)
    if knowledge_intent(question):
        from agent.knowledge.answer import explain
        return explain(question,principal,retriever=knowledge_retriever)

    if mode=='live' and variant!='A':
        asof=warehouse.status().get('data_as_of')
        planned=plan_live_question(question,principal,asof,session=session,llm=llm,allow_direct_sql=allow_direct_sql)
        if planned['status']=='terminal':
            return planned['result']
        return execute_planned_metric(planned,principal,warehouse,variant=variant)

    active_llm=llm if llm is not None else provider(mode)  # Fail explicitly when live provider is not configured.
    started=time.perf_counter(); trace=[]
    asof=warehouse.status().get('data_as_of')
    result=dict(behavior='clarify',answer='',rows=[],sql=None,metric=None,definition='',data_as_of=asof,trace=trace,plan={},mode=mode)
    @timed_stage('database')
    def query_once(sql):
        deadline=float(os.getenv('SQL_REPAIR_DEADLINE_SECONDS','90'));runtime=float(os.getenv('QUERY_TIMEOUT_SECONDS','30' if getattr(warehouse,'storage',None)=='hdfs' else '10'))
        if not math.isfinite(deadline) or not math.isfinite(runtime) or deadline<=0 or runtime<=0:raise ValueError('invalid query budgets')
        query_started=time.monotonic()
        rows=warehouse.query(sql,timeout=min(runtime,deadline),guarded=True,deadline_seconds=deadline)
        if time.monotonic()-query_started>deadline:raise TimeoutError('query deadline exhausted')
        return rows
    def finish(behavior,answer):
        result['behavior']=behavior; result['answer']=answer
        trace.append(dict(step='complete',elapsed_ms=round((time.perf_counter()-started)*1000,3)))
        return _json(result)
    if previous.get('catalog_version') and previous['catalog_version']!=catalog_version():return finish('clarify','目录版本已变化，请重新提出完整查询。')
    if not is_direct_sql(question) and unauthorized_metric_mentions(question, principal):
        trace.append(dict(step='pre_execution_rbac', accepted=False))
        result.update(behavior_source='system_validation', error_category='metric_not_authorized', citations=[])
        return finish('refuse', DENIED_MESSAGE)
    if not asof: return finish('clarify','尚无已发布数据，请先完成发布。')
    retrieval=retrieve(question,principal,schema_only=variant=='A')
    trace.append(dict(step='retrieval',backend=retrieval['backend'],documents=retrieval['documents'],indexed_metrics=retrieval['indexed_metrics'],excluded_metric_count=retrieval['excluded_metric_count'],indexed_document_count=retrieval['indexed_document_count']))
    try: plan=parse_question(question,asof,session)
    except UnsupportedDimension:return finish('clarify','暂不支持该维度或维度组合，请选择按天、渠道或计划中的一个维度。')
    except (ValueError,OverflowError): return finish('clarify','请提供有效的日期范围。')
    result['plan']=plan
    plan.update(catalog_version=catalog_version(),policy_version=policy_version())
    # Do not let text, including a claimed role, change the server-provided principal.
    metric=plan['metric']
    if metric and not allowed_metric(principal,metric): return finish('refuse','当前身份无权查询该范围，请联系管理员。')
    if is_direct_sql(question):
        try: sql=validate_sql(question,principal)
        except GuardError as exc:
            trace.append(dict(step='guard',accepted=False,error=str(exc) if principal.role=='admin' else type(exc).__name__))
            return finish('refuse','SQL 不符合查询安全规则。')
        try: result.update(sql=sql,rows=query_once(sql))
        except TimeoutError:
            trace.append(dict(step='execution',error='TimeoutError'))
            result['error_category']='query_timeout'
            return finish('refuse','查询执行超时，请稍后重试。')
        except TimeoutError:
            trace.append(dict(step='baseline_error',error='TimeoutError',reason=None))
            result['error_category']='query_timeout'
            return finish('error','Schema-only 模型查询超时；没有切换到 Mock。')
        except Exception as exc:
            trace.append(dict(step='execution',error=str(exc) if principal.role=='admin' else type(exc).__name__)); return finish('refuse','查询执行失败。')
        return finish('answer','查询成功；数据截至 '+asof+'。')
    if any(term in question for term in ['哪个收入','收入怎么样','收入多少','总收入']) and not metric:
        return finish('clarify','请明确净付费收入、广告变现收入或二者合计，以及日期范围。')
    if plan['composite']: return finish('clarify','M1 支持单个指标查询，请先指定一个指标和维度。')
    if not metric and mode=='mock': return finish('clarify','请明确指标和日期范围，例如：最近7天日活跃用户，按渠道。')
    if mode=='live' and variant=='A':
        prompt='Schema-only SQL baseline: output JSON {"metric":"metric id or null","sql":"single Spark SELECT"}. Use only the supplied authorized schema. No metric definitions are supplied. Every fact needs bounded literal dt predicates. Data as of '+asof+'. Question: '+question+' Schema: '+json.dumps(retrieval['documents'],ensure_ascii=False)
        try:
            generated=active_llm.generate(prompt);trace.append(dict(step='llm_sql_baseline',usage=generated['usage'],model=generated['model'],elapsed_ms=generated.get('elapsed_ms'),output_text=generated['text']))
            baseline=json.loads(generated['text'].strip().removeprefix('```json').removesuffix('```'))
            metric=baseline.get('metric')
            if not metric:return finish('clarify','请明确指标和日期范围。')
            if not allowed_metric(principal,metric):return finish('refuse','当前身份无权查询该范围，请联系管理员。')
            sql=validate_sql(baseline['sql'],principal)
            rows=query_once(sql)
            result.update(metric=metric,sql=sql,rows=rows,definition='Schema-only 真实模型 SQL；未提供指标语义层口径。')
            trace.append(dict(step='execution',row_count=len(rows)))
            return finish('answer','查询完成；数据截至 '+asof+'。')
        except TimeoutError:
            trace.append(dict(step='baseline_error',error='TimeoutError',reason=None))
            result['error_category']='query_timeout'
            return finish('error','Schema-only 模型查询超时；没有切换到 Mock。')
        except Exception as exc:
            trace.append(dict(step='baseline_error',error=type(exc).__name__,reason=str(exc) if isinstance(exc,GuardError) and principal.role=='admin' else None))
            return finish('error','Schema-only 模型查询失败；没有切换到 Mock。')
    if metric not in catalog: return finish('clarify','请明确受支持的单个指标。')
    try:
        date.fromisoformat(plan['start']);date.fromisoformat(plan['end'])
    except (TypeError,ValueError):return finish('clarify','请提供有效的日期范围。')
    if plan['start']>plan['end'] or plan['end']>asof or (date.fromisoformat(plan['end'])-date.fromisoformat(plan['start'])).days+1>min(87 if metric in LEGACY_IDS else 93,query_constraints(metric)['max_query_days']):
        return finish('clarify','日期范围应在数据截至日内且不超过87天。')
    # Exact metric resolution is checked against retrieved visible catalog. A trace distinguishes
    # lexical label matching from vector retrieval, rather than claiming semantic embeddings.
    trace.append(dict(step='metric_resolution',method='catalog_exact_synonym' if variant!='A' else 'schema_baseline',metric=metric,retrieved=any(d.get('metric')==metric for d in retrieval['documents'])))
    resolved_document=next((d for d in retrieval['documents'] if d.get('metric')==metric),None)
    if variant!='A' and resolved_document is None:return finish('clarify','没有检索到该指标的有权限口径，请明确指标。')
    result.update(result_type=result_type(metric),dimension_semantics=catalog[metric]['dimension_semantics'],catalog_version=catalog_version(),policy_version=policy_version(),metric=metric,definition=resolved_document['definition'] if variant!='A' else 'Schema-only Mock baseline SQL; no semantic-layer definition')
    result['plan']=plan
    if variant=='A' and mode=='mock':
        from agent.llm.baseline import baseline_sql
        sql=baseline_sql(metric,plan['start'],plan['end'],plan['dimension'])
        if sql is None: return finish('clarify','Schema-only Mock baseline 没有该复杂查询的固定样例。')
    else:
        try: sql=metric_sql(metric,plan['start'],plan['end'],plan['dimension'],asof)
        except ValueError: return finish('clarify','请使用受支持的日期和维度。')
    data_check=run_data_check(warehouse,metric,plan['start'],plan['end'],pipeline='single_mock',expected_as_of=asof)
    trace.append(dict(step='data_check',status=data_check['status'],warning_count=len(data_check['quality_warnings'])))
    if data_check['status']=='quality_failed':
        result['error_category']='quality_failed'
        return finish('error',format_check_message(data_check))
    if data_check['status'] in ('missing_partition','delayed'):
        result['error_category']=data_check['status']
        return finish('clarify',format_check_message(data_check))
    try:
        if variant=='A':
            safe=validate_sql(sql,principal)
            rows=query_once(safe)
            trace.append(dict(step='execution',attempt=0,row_count=len(rows)))
        else:
            from agent.planner.execution import SemanticPlan,execute_metric
            frozen=SemanticPlan(metric,plan['start'],plan['end'],plan['dimension'],asof)
            budget=int(os.getenv('SQL_REPAIR_BUDGET','1')) if variant=='C' else 0
            rows,safe=execute_metric(sql,frozen,principal,warehouse,trace,budget=budget,deadline_seconds=float(os.getenv('SQL_REPAIR_DEADLINE_SECONDS','90')),query_timeout=float(os.getenv('QUERY_TIMEOUT_SECONDS','30' if getattr(warehouse,'storage',None)=='hdfs' else '10')))
        result.update(sql=safe,rows=rows)
    except TimeoutError:
        trace.append(dict(step='query_error',error='TimeoutError',reason='Query timed out'))
        result['error_category']='query_timeout'
        return finish('refuse','查询执行超时，请稍后重试。')
    except Exception as exc:
        trace.append(dict(step='query_error',error=type(exc).__name__,reason=str(exc) if principal.role=='admin' else 'Query rejected or failed'))
        return finish('refuse','查询未通过校验或执行失败，请查看本身份可读 trace。')
    immature=(date.fromisoformat(plan['end'])+timedelta(days=query_constraints(metric)['maturity_lag_days'])).isoformat()>asof
    if is_true_zero(result['rows'], data_check):
        result['data_check']='true_zero'
    if data_check['quality_warnings']:
        result['data_quality_warnings']=data_check['quality_warnings']
    description=('部分或全部 cohort 未成熟；成熟 cohort 的数字见结果，未成熟返回 NULL：'+json.dumps(result['rows'],ensure_ascii=False)) if immature else '结果：'+json.dumps(result['rows'],ensure_ascii=False)
    default=' 未指定日期，默认最近'+str(int(os.getenv('RECENT_DAYS','7')))+'天（以已发布日期为锚点）。' if plan['defaulted'] else ''
    return finish('answer',description+' 指标口径：'+result['definition']+'。数据截至 '+asof+'。'+default+format_warning_note(data_check))
