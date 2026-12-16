"""Structured Spark error protocol; never infer retry permission from message text."""

def serialize_spark_error(exc,cancelled_job_ids=()):
    error_class=None
    module=type(exc).__module__
    if module.startswith('pyspark.errors.'):
        getter=getattr(exc,'getErrorClass',None)
        if callable(getter):
            try:
                value=getter()
                if isinstance(value,str):error_class=value
            except Exception:pass
    return dict(error=str(exc),exception_type=type(exc).__name__,exception_module=module,
                error_class=error_class,cancelled_job_ids=sorted(cancelled_job_ids))


def retryable_spark_response(exception_type,exception_module,error_class):
    if not all(isinstance(value,str) for value in (exception_type,exception_module,error_class)):return False
    if not exception_module.startswith('pyspark.errors.'):return False
    root=error_class.split('.',1)[0]
    if exception_type=='ParseException':return root=='PARSE_SYNTAX_ERROR'
    return exception_type=='AnalysisException' and root in {
        'UNRESOLVED_COLUMN','UNRESOLVED_FIELD','TABLE_OR_VIEW_NOT_FOUND',
    }
