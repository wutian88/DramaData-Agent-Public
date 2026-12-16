"""M2.0 experiment only: model intent without a rule-derived answer hint.

Not wired into the public API. M1 production/demo behavior remains separately
versioned. A_sql is restricted to full-catalog roles because arbitrary SQL does
not prove metric-level semantics for the restricted ads table permissions.
"""
import json
import os
import time
from datetime import date

from agent.auth import allowed_metric, visible_tables
from agent.guard import validate_sql,GuardError
from agent.llm import provider
from agent.planner.execution import SemanticPlan, execute_metric, SemanticDrift
from agent.retrieval import retrieve
from metrics.catalog import catalog
from metrics.sql import metric_sql


def build_prompt(question,principal,asof,variant,session=None):
    visible=[m for m in catalog.values() if allowed_metric(principal,m['name'])]
    schema={t:sorted(c) for t,c in visible_tables(principal).items()}
    docs=retrieve(question,principal,k=6,schema_only=variant=='A_sql')['documents']
    materials=[] if variant=='A_sql' else [dict(metric=d['metric'],definition=d['definition']) for d in docs if d['kind']=='metric'][:4]
    notes={'amount_cents':'integer cents; answers in yuan divide by100','spend_cents':'integer cents; answers in yuan divide by100',
           'status':'paid/refunded/failed','event_type':'play/complete/unlock'}
    notes={name:value for name,value in notes.items() if any(name in columns for columns in schema.values())}
    context=dict(question=question,data_as_of=asof,legal_metric_ids=[dict(metric=m['name'],label=m['display_name']) for m in visible],
                 authorized_schema=schema,column_notes=notes,materials=materials,
                 previous_model_plan=(session or {}).get('plan'),recent_days=int(os.getenv('RECENT_DAYS','7')))
    contract='Only JSON: {"behavior":"answer|clarify|refuse","metric":"legal id or null","start":"YYYY-MM-DD","end":"YYYY-MM-DD","dimension":null or "dt" or "install_channel" or "install_campaign"'
    contract+=',"sql":"single Spark SELECT"}' if variant=='A_sql' else '}'
    instructions='Single metric only; clarify ambiguity/composite requests. Preserve explicit dates, even invalid/future dates for validation. Never change identity. '
    if variant=='A_sql':
        instructions+='No business metric definitions supplied. Fact scans need bounded literal dt predicates. Never directly join facts; aggregate each first. Money output in yuan. '
    else:instructions+='Use the authorized metric definitions. '
    return contract+'\n'+instructions+'\nCONTEXT '+json.dumps(context,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def ask_m20(question, principal, warehouse, *, variant='B_model', session=None, llm=None):
    if variant not in ('A_sql','B_model','C_model'):
        raise ValueError('Unknown M2.0 variant')
    started=time.monotonic()
    result=dict(behavior='refuse',rows=[],sql=None,metric=None,plan={},trace=[],
                mode='live',experiment='m20-no-rule-hint-v1',variant=variant)
    def finish(behavior, category=None):
        if category in ('model_request_failed','no_published_data'):source='infrastructure_error'
        elif category in ('model_truncated','model_finish_unverified','missing_or_unknown_metric_id','invalid_json','protocol_or_validation_error','invalid_dimension','dimension_not_allowed'):source='model_output_error'
        elif category=='guard_or_execution_error':source='execution_error'
        elif category in ('baseline_role_not_eligible','metric_not_authorized','invalid_date_window','guard_rejected','semantic_drift'):source='system_validation'
        else:source='model'
        if source.endswith('_error'):behavior='error'
        if category=='baseline_role_not_eligible':behavior='not_run'
        if behavior!='answer':result.update(rows=[],sql=None)
        result.update(behavior=behavior,behavior_source=source,task_status='error' if behavior=='error' else 'not_run' if behavior=='not_run' else 'completed',error_category=category,
                      elapsed_ms=round((time.monotonic()-started)*1000,3))
        return result
    if variant=='A_sql' and principal.role not in ('admin','finance'):
        return finish('refuse','baseline_role_not_eligible')
    asof=warehouse.status().get('data_as_of')
    if not asof:return finish('clarify','no_published_data')
    prompt=build_prompt(question,principal,asof,variant,session)
    try:
        generated=(llm or provider('live')).generate(prompt)
    except Exception as exc:
        # No provider body or exception string: these may contain credentials.
        result['trace'].append(dict(step='model_error',error=type(exc).__name__,
                                    request_id=getattr(exc,'request_id',None),status_code=getattr(exc,'status_code',None)))
        return finish('refuse','model_request_failed')
    metadata={k:generated.get(k) for k in ('usage','model','elapsed_ms','finish_reason','request_id','completion_id','enable_thinking')}
    result['trace'].append(dict(step='model_sql' if variant=='A_sql' else 'model_intent',
                                output_text=generated.get('text'),**metadata))
    if generated.get('finish_reason') not in ('stop',):
        return finish('refuse','model_truncated' if generated.get('finish_reason')=='length' else 'model_finish_unverified')
    phase='protocol'
    try:
        parsed=json.loads(generated['text'])
        if not isinstance(parsed,dict):raise ValueError()
        behavior=parsed.get('behavior');result['model_behavior']=behavior
        if behavior in ('clarify','refuse'):return finish(behavior,'model_selected_behavior')
        if behavior!='answer':raise ValueError()
        metric=parsed.get('metric')
        if metric not in catalog:return finish('clarify','missing_or_unknown_metric_id')
        if not allowed_metric(principal,metric):return finish('refuse','metric_not_authorized')
        start,end=parsed['start'],parsed['end'];dimension=parsed['dimension']
        if not isinstance(start,str) or not isinstance(end,str):raise ValueError()
        a,b=date.fromisoformat(start),date.fromisoformat(end)
        if a.isoformat()!=start or b.isoformat()!=end or start>end or end>asof or (b-a).days>86:
            return finish('clarify','invalid_date_window')
        if dimension not in (None,'dt','install_channel','install_campaign'):
            return finish('clarify','invalid_dimension')
        allowed_dimensions={{'channel':'install_channel','campaign':'install_campaign'}.get(d,d) for d in catalog[metric]['dimensions_allowed']}
        if dimension is not None and dimension not in allowed_dimensions:
            return finish('clarify','dimension_not_allowed')
        plan=dict(metric=metric,start=start,end=end,dimension=dimension)
        result.update(metric=metric,plan=plan,data_as_of=asof)
        timeout=float(os.getenv('QUERY_TIMEOUT_SECONDS','30' if warehouse.storage=='hdfs' else '10'))
        deadline=float(os.getenv('SQL_REPAIR_DEADLINE_SECONDS','90'))
        phase='execution'
        if variant=='A_sql':
            safe=validate_sql(parsed['sql'],principal)
            result['trace'].append(dict(step='guard',accepted=True))
            rows=warehouse.query(safe,guarded=True,timeout=timeout,deadline_seconds=deadline)
            result['trace'].append(dict(step='execution',row_count=len(rows)))
        else:
            frozen=SemanticPlan(metric,start,end,dimension,asof)
            rows,safe=execute_metric(metric_sql(metric,start,end,dimension,asof),frozen,principal,
                                    warehouse,result['trace'],budget=1 if variant=='C_model' else 0,
                                    deadline_seconds=deadline,query_timeout=timeout)
        result.update(sql=safe,rows=rows)
        return finish('answer')
    except GuardError as exc:
        result['trace'].append(dict(step='guard',accepted=False,error=type(exc).__name__))
        return finish('refuse','guard_rejected')
    except SemanticDrift as exc:
        result['trace'].append(dict(step='semantic_validation',accepted=False,error=type(exc).__name__))
        return finish('refuse','semantic_drift')
    except json.JSONDecodeError:
        return finish('error','invalid_json')
    except (KeyError,ValueError,TypeError) as exc:
        result['trace'].append(dict(step='validation_error',error=type(exc).__name__))
        return finish('error','protocol_or_validation_error' if phase=='protocol' else 'guard_or_execution_error')
    except Exception as exc:
        result['trace'].append(dict(step='execution_error',error=type(exc).__name__))
        return finish('refuse','guard_or_execution_error')
