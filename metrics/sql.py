"""Bounded M1 Spark-compatible SQL. All revenue facts aggregate before joins."""
from datetime import date,timedelta
import sqlglot
from sqlglot import exp
from metrics.catalog import catalog

DIMS={'channel':'install_channel_id','install_channel':'install_channel_id','campaign':'install_campaign_id','install_campaign':'install_campaign_id'}

def _legacy_metric_sql(metric,start,end,dimension=None,data_as_of=None):
    # All identifiers come from this allow-list; date values are parsed before interpolation.
    start=date.fromisoformat(start).isoformat(); end=date.fromisoformat(end).isoformat()
    if dimension not in [None,'dt',*DIMS]: raise ValueError('unsupported dimension')
    if metric not in catalog:raise ValueError('unknown metric')
    spec=catalog[metric];strategy=spec['strategy'];kind=strategy['kind']
    def qualify(expression,alias='f'):
        tree=sqlglot.parse_one(expression,read='spark')
        for column in tree.find_all(exp.Column):column.set('table',exp.to_identifier(alias))
        return tree.sql(dialect='spark')
    def filters(item):return ''.join(' AND '+qualify(value) for value in item['filters'])
    user_dim=DIMS.get(dimension)
    grouped=dimension is not None
    def one(table,expr,extra='',date_col='dt',cohort=False):
        key='f.'+date_col if dimension=='dt' else ('f.' if table=='dwd_users' else 'u.')+user_dim if user_dim else None
        join=' JOIN dwd_users u ON f.user_id = u.user_id' if (user_dim or cohort) and table!='dwd_users' else ''
        return 'SELECT '+(key+' AS dimension, ' if key else '')+expr+' AS value FROM '+table+' f'+join+f" WHERE (f.{date_col} BETWEEN '{start}' AND '{end}')"+extra+(' GROUP BY '+key if key else '')
    def spend(expr):
        key='dt' if dimension=='dt' else 'channel_id' if dimension in ['channel','install_channel'] else 'campaign_id' if grouped else None
        return 'SELECT '+(key+' AS dimension, ' if key else '')+expr+f" AS value FROM dwd_spend WHERE (dt BETWEEN '{start}' AND '{end}')"+(' GROUP BY '+key if key else '')
    def combine(a,b,expr):
        select='COALESCE(a.dimension,b.dimension) AS dimension, ' if grouped else ''
        on='a.dimension = b.dimension' if grouped else '1 = 1'
        return f'WITH a AS ({a}), b AS ({b}) SELECT {select}{expr} AS value FROM a FULL OUTER JOIN b ON {on}'
    if kind=='aggregate':
        part=spec['numerator']
        if part['source']=='dwd_spend':return spend(part['expr'])
        return one(part['source'],qualify(part['expr']),filters(spec),date_col=strategy['date_column'])
    if kind=='active_payer_ratio':
        # Deduplicate each fact on user and optional day before joining.
        key='u.'+user_dim if user_dim else 'a.dt' if dimension=='dt' else None
        day=", dt" if dimension=='dt' else ''
        on='a.user_id = p.user_id'+(' AND a.dt = p.dt' if dimension=='dt' else '')
        users_join=' JOIN dwd_users u ON a.user_id = u.user_id' if user_dim else ''
        return (f"WITH a AS (SELECT user_id{day} FROM dwd_activity WHERE dt BETWEEN '{start}' AND '{end}' GROUP BY user_id{day}), "
                f"p AS (SELECT user_id{day} FROM dwd_orders WHERE dt BETWEEN '{start}' AND '{end}' AND status IN ('paid','refunded') GROUP BY user_id{day}) "
                +'SELECT '+(key+' AS dimension, ' if key else '')
                +'CAST(COUNT(p.user_id) AS DOUBLE) / NULLIF(COUNT(a.user_id),0) AS value FROM a LEFT JOIN p ON '+on+users_join
                +(' GROUP BY '+key if key else ''))
    if kind=='ratio':
        return combine(metric_sql(strategy['numerator_metric'],start,end,dimension,data_as_of),metric_sql(strategy['denominator_metric'],start,end,dimension,data_as_of),'COALESCE(a.value,0) * 1.0 / NULLIF(b.value,0)')
    if kind=='net_difference':
        return combine(metric_sql(strategy['gross_metric'],start,end,dimension,data_as_of),metric_sql(strategy['refund_metric'],start,end,dimension,data_as_of),'COALESCE(a.value,0) - COALESCE(b.value,0)')
    if kind=='same_source_ratio':
        if spec['numerator']['source']!=spec['denominator']['source']:raise ValueError('ratio source mismatch')
        return spend('CAST(('+spec['numerator']['expr']+') AS DOUBLE) / NULLIF('+spec['denominator']['expr']+',0)')
    if kind=='retention':
        next_end=(date.fromisoformat(end)+timedelta(days=1)).isoformat()
        key='u.install_date' if dimension=='dt' else 'u.'+user_dim if user_dim else None
        mature=data_as_of and end < data_as_of
        if data_as_of and ((dimension!='dt' and not mature) or start>=data_as_of):
            # No activity is needed when every emitted cohort is immature.
            # Keep cohort presence/NULL semantics without a join Catalyst removes.
            return one('dwd_users','SUM(CAST(NULL AS DOUBLE))',date_col='install_date')
        expr='CAST(COUNT(DISTINCT CASE WHEN a.user_id IS NOT NULL THEN u.user_id END) AS DOUBLE) / NULLIF(COUNT(DISTINCT u.user_id),0)' if mature else 'SUM(CAST(NULL AS DOUBLE))'
        if dimension=='dt':
            expr=f"CASE WHEN u.install_date < '{data_as_of}' THEN CAST(COUNT(DISTINCT CASE WHEN a.user_id IS NOT NULL THEN u.user_id END) AS DOUBLE) / NULLIF(COUNT(DISTINCT u.user_id),0) ELSE NULL END"
        return f"WITH a AS (SELECT DISTINCT user_id, dt FROM dwd_activity WHERE (dt BETWEEN '{start}' AND '{next_end}')) SELECT "+(key+' AS dimension, ' if key else '')+expr+f" AS value FROM dwd_users u LEFT JOIN a ON u.user_id = a.user_id AND CAST(a.dt AS DATE) = DATE_ADD(CAST(u.install_date AS DATE),1) WHERE (u.install_date BETWEEN '{start}' AND '{end}')"+(' GROUP BY '+key if key else '')
    if kind=='cohort_roas':
        window=strategy['window_days']
        horizon=(date.fromisoformat(end)+timedelta(days=window-1)).isoformat()
        mature=data_as_of and horizon<=data_as_of
        all_immature=data_as_of and (date.fromisoformat(start)+timedelta(days=window-1)).isoformat()>data_as_of
        if data_as_of and ((dimension!='dt' and not mature) or all_immature):
            return spend('SUM(CAST(NULL AS DOUBLE))')
        skey='dt' if dimension=='dt' else 'channel_id' if dimension in ['channel','install_channel'] else 'campaign_id' if grouped else None
        rkey='u.install_date' if dimension=='dt' else 'u.'+user_dim if user_dim else None
        def revenue(metric_ref):
            item=catalog[metric_ref];table=item['numerator']['source'];expression=qualify(item['numerator']['expr']);status=filters(item)
            return 'SELECT '+(rkey+' AS dimension, ' if rkey else '')+expression+' AS value FROM '+table+" f JOIN dwd_users u ON f.user_id = u.user_id "+f"WHERE (f.dt BETWEEN '{start}' AND '{horizon}') AND (u.install_date BETWEEN '{start}' AND '{end}') AND f.dt >= u.install_date AND CAST(f.dt AS DATE) < DATE_ADD(CAST(u.install_date AS DATE),{window})"+status+(' GROUP BY '+rkey if rkey else '')
        ctes=['s AS ('+spend(catalog[strategy['spend_metric']]['numerator']['expr'])+')','g AS ('+revenue(strategy['gross_metric'])+')','r AS ('+revenue(strategy['refund_metric'])+')','v AS ('+revenue(strategy['ad_metric'])+')']
        expr='CAST(COALESCE(g.value,0)-COALESCE(r.value,0)+COALESCE(v.value,0) AS DOUBLE)/NULLIF(s.value,0)' if mature else 'NULL'
        if dimension=='dt':
            cutoff=(date.fromisoformat(data_as_of)-timedelta(days=window-1)).isoformat()
            expr=f"CASE WHEN s.dimension <= '{cutoff}' THEN CAST(COALESCE(g.value,0)-COALESCE(r.value,0)+COALESCE(v.value,0) AS DOUBLE)/NULLIF(s.value,0) ELSE NULL END"
        return 'WITH '+', '.join(ctes)+' SELECT '+('s.dimension, ' if grouped else '')+expr+' AS value FROM s '+ ' '.join('LEFT JOIN '+x+' ON '+('s.dimension = '+x+'.dimension' if grouped else '1 = 1') for x in ['g','r','v'])
    raise ValueError('unknown metric')

# Explicit dispatch: adding a YAML strategy cannot silently select a compiler.
from metrics.catalog import LEGACY_IDS, P1_CONTRACTS, query_constraints
COMPILER_REGISTRY={**{n:'m1' for n in LEGACY_IDS},**{n:'p1' for n in P1_CONTRACTS}}

from agent.observability import timed_stage

@timed_stage("compile")
def metric_sql(metric,start,end,dimension=None,data_as_of=None):
    if metric not in COMPILER_REGISTRY or metric not in catalog:raise ValueError('Unknown compiler metric')
    start=date.fromisoformat(start).isoformat();end=date.fromisoformat(end).isoformat()
    dimension={'channel':'install_channel','campaign':'install_campaign'}.get(dimension,dimension)
    allowed={{'channel':'install_channel','campaign':'install_campaign'}.get(d,d) for d in catalog[metric]['dimensions_allowed']}
    if dimension is not None and dimension not in allowed:raise ValueError('Unsupported metric dimension')
    limit=query_constraints(metric)['max_query_days']
    if start>end or (date.fromisoformat(end)-date.fromisoformat(start)).days+1>limit:raise ValueError('Metric date window exceeds bounded scan horizon')
    if data_as_of is not None and end>date.fromisoformat(data_as_of).isoformat():raise ValueError('Query exceeds data as of')
    if COMPILER_REGISTRY[metric]=='p1':
        if data_as_of is None:raise ValueError('P1 requires explicit observation cutoff')
        from metrics.p1 import metric_sql as p1_sql
        return p1_sql(metric,start,end,dimension,data_as_of)
    return _legacy_metric_sql(metric,start,end,dimension,data_as_of)
