import pytest
from agent.auth import Principal
from agent.planner.execution import SemanticPlan,execute_metric,_resolution_error
from metrics.sql import metric_sql
from warehouse.spark_backend import SparkQueryError

MODULE='pyspark.errors.exceptions.captured'
def payload(kind='AnalysisException',code='UNRESOLVED_COLUMN.WITH_SUGGESTION'):
 return dict(error='remote query error',exception_type=kind,exception_module=MODULE,error_class=code)

@pytest.mark.parametrize('kind,code',[('AnalysisException','UNRESOLVED_COLUMN.WITH_SUGGESTION'),('AnalysisException','UNRESOLVED_FIELD.WITHOUT_SUGGESTION'),('AnalysisException','TABLE_OR_VIEW_NOT_FOUND'),('ParseException','PARSE_SYNTAX_ERROR')])
def test_remote_typed_resolution_errors_preserve_bounded_canonical_repair(kind,code):
 p=SemanticPlan('gross_pay','2026-01-01','2026-01-07',None,'2026-01-14');canonical=metric_sql(p.metric,p.start,p.end,p.dimension,p.data_as_of);calls=[];trace=[]
 class Transport:
  def query(self,sql,**kwargs):
   calls.append(sql)
   if len(calls)==1:raise SparkQueryError(payload(kind,code))
   return [{'value':10}]
 rows,sql=execute_metric(canonical,p,Principal('remote-test','admin'),Transport(),trace,budget=1)
 assert rows==[{'value':10}] and len(calls)==2 and calls[0]==calls[1]==sql
 assert sum(x['step']=='self_correction' for x in trace)==1

@pytest.mark.parametrize('change',[
 {'error_class':'INSUFFICIENT_PRIVILEGES'}, {'error_class':'UNRESOLVED_COLUMN_EVIL'},
 {'exception_type':'PermissionError'}, {'exception_module':'application'},
 {'error_class':None}, {'exception_type':None}, {'error_class':['UNRESOLVED_COLUMN']},
])
def test_remote_permission_unknown_and_malformed_errors_are_not_retryable(change):
 assert not _resolution_error(SparkQueryError(dict(payload(),**change)))

def test_legacy_error_message_alone_never_enables_retry():
 assert not _resolution_error(SparkQueryError({'error':'[UNRESOLVED_COLUMN] permission denied'}))

def test_driver_serializer_keeps_structured_metadata_and_non_spark_errors_terminal():
 from warehouse.spark_errors import serialize_spark_error
 Remote=type('AnalysisException',(Exception,),{'__module__':MODULE,'getErrorClass':lambda self:'UNRESOLVED_COLUMN.WITH_SUGGESTION'})
 result=serialize_spark_error(Remote('missing'),{3,1})
 assert result==dict(payload(),error='missing',cancelled_job_ids=[1,3])
 result=serialize_spark_error(PermissionError('denied'))
 assert result['exception_type']=='PermissionError' and result['error_class'] is None
 assert not _resolution_error(SparkQueryError(result))
