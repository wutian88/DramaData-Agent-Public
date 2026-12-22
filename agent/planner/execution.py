"""M1 bounded correction by canonical regeneration from an immutable semantic plan.

No model edits SQL. Security/authorization errors and semantic drift are terminal.
Only syntax parse errors or typed backend parser/resolution errors are retryable.
"""
from dataclasses import dataclass
from datetime import date
import time,math
import sqlglot
from sqlglot import exp
from agent.guard import validate_sql,GuardError
from agent.auth import allowed_metric
from metrics.sql import metric_sql

@dataclass(frozen=True)
class SemanticPlan:
    metric:str
    start:str
    end:str
    dimension:str|None
    data_as_of:str
    def __post_init__(self):
        for field in [self.start,self.end,self.data_as_of]:date.fromisoformat(field)
        if self.start>self.end or self.end>self.data_as_of:raise ValueError('invalid semantic interval')

class SemanticDrift(ValueError):pass

def _tree(sql):
    statements=sqlglot.parse(sql,read='spark')
    if len(statements)!=1 or not isinstance(statements[0],exp.Select):raise GuardError('Only a single SELECT is repairable')
    return statements[0]

def _resolution_error(exc):
    from warehouse.spark_backend import SparkQueryError
    from warehouse.spark_errors import retryable_spark_response
    if isinstance(exc,SparkQueryError):
        return retryable_spark_response(exc.exception_type,exc.exception_module,exc.error_class)
    # Typed allow-list, never match arbitrary permission/error strings.
    try:
        from duckdb import BinderException,ParserException,CatalogException
        if isinstance(exc,(BinderException,ParserException,CatalogException)):return True
    except ImportError:pass
    try:
        from pyspark.errors import AnalysisException,ParseException
        if isinstance(exc,ParseException):return True
        if isinstance(exc,AnalysisException):
            name=exc.getErrorClass() or ''
            return name.startswith(('UNRESOLVED_COLUMN','UNRESOLVED_FIELD','TABLE_OR_VIEW_NOT_FOUND'))
    except ImportError:pass
    return False

from agent.observability import timed_stage

@timed_stage("execution")
def execute_metric(initial_sql,plan,principal,warehouse,trace,budget=1,deadline_seconds=90,query_timeout=10):
    if not isinstance(plan,SemanticPlan):raise TypeError('immutable SemanticPlan required')
    if not isinstance(budget,int) or not 0<=budget<=2:raise ValueError('repair budget must be 0..2')
    if not math.isfinite(deadline_seconds) or not math.isfinite(query_timeout) or deadline_seconds<=0 or query_timeout<=0:raise TimeoutError('query correction deadline exhausted')
    if not allowed_metric(principal,plan.metric):raise GuardError('Unauthorized metric')
    # Capture the canonical SQL once. Changes to catalog/plan during a retry cannot alter it.
    expected=metric_sql(plan.metric,plan.start,plan.end,plan.dimension,plan.data_as_of)
    canonical_tree=_tree(expected)
    sql=initial_sql;expires=time.monotonic()+deadline_seconds;corrections=0
    while True:
        if time.monotonic()>=expires:raise TimeoutError('query correction deadline exhausted')
        reason=None
        try:
            candidate=_tree(sql)
        except sqlglot.errors.ParseError:
            reason='syntax'
        if reason is None:
            # Guard first: an unsafe syntactically valid query is NEVER corrected.
            safe=validate_sql(sql,principal)
            if candidate!=canonical_tree:raise SemanticDrift('SQL differs from immutable metric/date/dimension/filter plan')
            trace.append(dict(step='guard',accepted=True,attempt=corrections))
            remaining=expires-time.monotonic()
            if remaining<=0:raise TimeoutError('query correction deadline exhausted')
            try:
                rows=timed_stage("database")(warehouse.query)(safe,timeout=min(query_timeout,remaining),guarded=True,deadline_seconds=remaining)
                if time.monotonic()>expires:raise TimeoutError('query correction deadline exhausted')
                trace.append(dict(step='execution',attempt=corrections,row_count=len(rows)))
                return rows,safe
            except Exception as exc:
                if isinstance(exc,(GuardError,PermissionError,SemanticDrift,TimeoutError)) or not _resolution_error(exc):raise
                reason='resolution'
                if corrections>=budget:raise
        if corrections>=budget:raise ValueError('syntax correction budget exhausted')
        corrections+=1
        trace.append(dict(step='self_correction',attempt=corrections,reason=reason,method='immutable_plan_regeneration',remaining_budget=budget-corrections))
        sql=expected
