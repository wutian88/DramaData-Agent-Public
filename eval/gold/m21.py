"""Independent P1 oracle: DWD rows only, no catalog, Agent or SQL imports.

Definitions and hand arithmetic are frozen in docs/M21_P1_METRICS.md.
Not wired into production evaluation until metric implementations exist.
"""
from datetime import date,timedelta

METRICS={'play_count','unlock_rate','arpu','arppu','ctr','retention_d7','roi_d7'}


def compute(data,metric,start,end,as_of,dimension=None):
    if metric not in METRICS:raise ValueError('Unsupported P1 metric')
    if dimension not in (None,'dt','install_channel','install_campaign'):raise ValueError('Unsupported dimension')
    if not start<=end<=as_of:raise ValueError('Invalid observed date window')
    users={u['user_id']:u for u in data['dwd_users']}
    def key(row,cohort=False):
        u=users.get(row.get('user_id'),row)
        if dimension=='dt':return u['install_date'] if cohort else row.get('dt',row.get('install_date'))
        if dimension=='install_channel':return row.get('channel_id',u.get('install_channel_id'))
        if dimension=='install_campaign':return row.get('campaign_id',u.get('install_campaign_id'))
        return None
    def observed(row):return start<=row.get('dt',row.get('install_date',''))<=end
    activity=[r for r in data['dwd_activity'] if r['event_type'] in ('play','complete','unlock')]
    plays=[r for r in activity if r['event_type']=='play']
    paid=[r for r in data['dwd_orders'] if r['status'] in ('paid','refunded')]
    cohort=metric in ('retention_d7','roi_d7')
    source=data['dwd_users'] if metric=='retention_d7' else data['dwd_spend'] if metric in ('ctr','roi_d7') else plays if metric in ('play_count','unlock_rate') else paid if metric=='arppu' else activity
    keys={key(r,cohort and source is data['dwd_users']) for r in source if observed(r)} if dimension else {None}
    result=[]
    for group in sorted(keys,key=str):
        def selected(row):return observed(row) and key(row)==group
        active={r['user_id'] for r in activity if selected(r)}
        playing={r['user_id'] for r in plays if selected(r)}
        payers={r['user_id'] for r in paid if selected(r)}
        def total(rows,people=None):return sum(r['amount_cents'] for r in rows if selected(r) and (people is None or r['user_id'] in people))
        def ratio(a,b):return a/b if b else None
        if metric=='play_count':value=sum(selected(r) for r in plays)
        elif metric=='unlock_rate':value=ratio(len(playing & {r['user_id'] for r in activity if selected(r) and r['event_type']=='unlock'}),len(playing))
        elif metric=='arpu':value=ratio((total(paid,active)-total(data['dwd_refunds'],active)+total(data['dwd_ad_revenue'],active))/100,len(active))
        elif metric=='arppu':value=ratio(total(paid)/100,len(payers))
        elif metric=='ctr':
            spend=[r for r in data['dwd_spend'] if selected(r)]
            value=ratio(sum(r['clicks'] for r in spend),sum(r['impressions'] for r in spend))
        else:
            members={u['user_id']:u for u in users.values() if start<=u['install_date']<=end and key(u,True)==group}
            horizon=group if dimension=='dt' else end
            mature=(date.fromisoformat(horizon)+timedelta(days=7 if metric=='retention_d7' else 6)).isoformat()<=as_of
            if not mature:value=None
            elif metric=='retention_d7':
                pairs={(r['user_id'],r['dt']) for r in activity if r['dt']<=as_of}
                retained=sum((uid,(date.fromisoformat(u['install_date'])+timedelta(days=7)).isoformat()) in pairs for uid,u in members.items())
                value=ratio(retained,len(members))
            else:
                revenue=0
                for rows,sign in ((paid,1),(data['dwd_refunds'],-1),(data['dwd_ad_revenue'],1)):
                    for r in rows:
                        u=members.get(r['user_id'])
                        if u and 0<=(date.fromisoformat(r['dt'])-date.fromisoformat(u['install_date'])).days<7 and r['dt']<=as_of:revenue+=sign*r['amount_cents']
                spend=sum(r['spend_cents'] for r in data['dwd_spend'] if selected(r))
                value=ratio(revenue-spend,spend)
        result.append(dict(dimension=group,value=value) if dimension else dict(value=value))
    return result
