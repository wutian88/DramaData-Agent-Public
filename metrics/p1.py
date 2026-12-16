"""P1 bounded SQL compiler behind the explicit public compiler registry.

All inputs are typed allowlisted identifiers and canonical ISO dates. Facts
are reduced to user/day before joining. Independent oracle lives under eval.
"""
from datetime import date,timedelta
from metrics.sql import metric_sql as m1_sql

IDS={'play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7'}
DIMS={None:None,'dt':'dt','install_channel':'install_channel_id','install_campaign':'install_campaign_id'}


def metric_sql(metric,start,end,dimension,as_of):
    start=date.fromisoformat(start).isoformat();end=date.fromisoformat(end).isoformat();as_of=date.fromisoformat(as_of).isoformat()
    if metric not in IDS or dimension not in DIMS or not start<=end<=as_of:raise ValueError('Invalid P1 query plan')
    max_window={'retention_d7':86,'roi_d7':87}.get(metric,93)
    if (date.fromisoformat(end)-date.fromisoformat(start)).days+1>max_window:raise ValueError('P1 query window exceeds bounded scan limit')
    grouped=dimension is not None;daily=dimension=='dt';user_dim=DIMS[dimension] if not daily else None
    window=lambda alias: f"{alias}.dt BETWEEN '{start}' AND '{end}'"
    key='a.dt' if daily else 'u.'+user_dim if user_dim else None
    fields=(key+' AS dimension, ') if grouped else ''
    group=(' GROUP BY '+key) if grouped else ''
    user_join=' JOIN dwd_users u ON a.user_id=u.user_id' if user_dim else ''
    if metric=='play_count':
        return 'SELECT '+fields+"COUNT(a.event_id) AS value FROM dwd_activity a"+user_join+" WHERE "+window('a')+" AND a.event_type='play'"+group
    if metric=='ctr':
        k='dt' if daily else 'channel_id' if dimension=='install_channel' else 'campaign_id' if grouped else None
        return 'SELECT '+(k+' AS dimension, ' if k else '')+"SUM(clicks)*1.0/NULLIF(SUM(impressions),0) AS value FROM dwd_spend WHERE dt BETWEEN '"+start+"' AND '"+end+"'"+(' GROUP BY '+k if k else '')
    if metric=='roi_d7':
        q=m1_sql('roas_d7',start,end,dimension,as_of)
        return 'SELECT '+('r.dimension, ' if grouped else '')+'r.value-1 AS value FROM ('+q+') r'
    if metric=='arppu':
        g=m1_sql('gross_pay',start,end,dimension,as_of);p=m1_sql('pay_users',start,end,dimension,as_of)
        return 'WITH g AS ('+g+'), p AS ('+p+') SELECT '+('g.dimension, ' if grouped else '')+'g.value/NULLIF(p.value,0) AS value FROM g JOIN p ON '+('g.dimension=p.dimension' if grouped else '1=1')
    if metric=='retention_d7':
        horizon=(date.fromisoformat(end)+timedelta(days=7)).isoformat()
        k='u.install_date' if daily else 'u.'+user_dim if user_dim else None
        ratio='COUNT(DISTINCT CASE WHEN a.user_id IS NOT NULL THEN u.user_id END)*1.0/NULLIF(COUNT(DISTINCT u.user_id),0)'
        cutoff=(date.fromisoformat(as_of)-timedelta(days=7)).isoformat()
        if (not daily and horizon>as_of) or start>cutoff:
            # Emit cohort presence/NULL directly; an unused activity join is
            # removed by Catalyst and cannot satisfy physical scan evidence.
            return 'SELECT '+(k+' AS dimension, ' if k else '')+f"SUM(CAST(NULL AS DOUBLE)) AS value FROM dwd_users u WHERE u.install_date BETWEEN '{start}' AND '{end}'"+(' GROUP BY '+k if k else '')
        expr=(f"CASE WHEN u.install_date<='{cutoff}' THEN {ratio} ELSE NULL END" if daily else ratio if horizon<=as_of else 'SUM(CAST(NULL AS DOUBLE))')
        return f"WITH a AS (SELECT user_id,dt FROM dwd_activity WHERE dt BETWEEN '{start}' AND '{min(horizon,as_of)}' AND event_type IN ('play','complete','unlock') GROUP BY user_id,dt) SELECT "+(k+' AS dimension, ' if k else '')+expr+f" AS value FROM dwd_users u LEFT JOIN a ON u.user_id=a.user_id AND CAST(a.dt AS DATE)=DATE_ADD(CAST(u.install_date AS DATE),7) WHERE u.install_date BETWEEN '{start}' AND '{end}'"+(' GROUP BY '+k if k else '')
    day=',dt' if daily else '';join='a.user_id=p.user_id'+(' AND a.dt=p.dt' if daily else '')
    selected=" AND event_type='play'" if metric=='unlock_rate' else " AND event_type IN ('play','complete','unlock')"
    a=f"SELECT user_id{day} FROM dwd_activity WHERE dt BETWEEN '{start}' AND '{end}'{selected} GROUP BY user_id{day}"
    if metric=='unlock_rate':
        p=f"SELECT user_id{day} FROM dwd_activity WHERE dt BETWEEN '{start}' AND '{end}' AND event_type='unlock' GROUP BY user_id{day}"
        return 'WITH a AS ('+a+'), p AS ('+p+') SELECT '+fields+'COUNT(p.user_id)*1.0/NULLIF(COUNT(a.user_id),0) AS value FROM a LEFT JOIN p ON '+join+user_join+group
    ctes=['a AS ('+a+')'];joins=[]
    for alias,table,where in [('p','dwd_orders'," AND status IN ('paid','refunded')"),('r','dwd_refunds',''),('v','dwd_ad_revenue','')]:
        q=f"SELECT user_id{day},SUM(amount_cents) AS cents FROM {table} WHERE dt BETWEEN '{start}' AND '{end}'{where} GROUP BY user_id{day}"
        ctes.append(alias+' AS ('+q+')');joins.append(' LEFT JOIN '+alias+' ON a.user_id='+alias+'.user_id'+(' AND a.dt='+alias+'.dt' if daily else ''))
    return 'WITH '+', '.join(ctes)+' SELECT '+fields+'SUM(COALESCE(p.cents,0)-COALESCE(r.cents,0)+COALESCE(v.cents,0))/100.0/NULLIF(COUNT(a.user_id),0) AS value FROM a'+''.join(joins)+user_join+group
