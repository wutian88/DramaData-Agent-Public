"""Independent gold calculations: reads DWD rows, never imports Agent or catalog."""
from datetime import date,timedelta
from collections import defaultdict

def compute(data,metric,start,end,data_as_of,dimension=None):
    users={u['user_id']:u for u in data['dwd_users']}
    present_keys=defaultdict(set)
    groups=defaultdict(lambda: {'active':set(),'paid':set(),'new':set(),'retained':set(),'gross':0,'refund':0,'ad':0,'spend':0,'installs':0,'cohort_gross':0,'cohort_refund':0,'cohort_ad':0})
    if dimension is None: groups[None]
    def key(row,cohort=False):
        u=users.get(row.get('user_id'),{})
        if dimension=='dt': return u.get('install_date') if cohort else row.get('dt',row.get('install_date'))
        if dimension in ('channel','install_channel'): return row.get('channel_id',u.get('install_channel_id',row.get('install_channel_id')))
        if dimension in ('campaign','install_campaign'): return row.get('campaign_id',u.get('install_campaign_id',row.get('install_campaign_id')))
        return None
    activity={(r['user_id'],r['dt']) for r in data['dwd_activity']}
    for u in users.values():
        if start<=u['install_date']<=end:
            present_keys['new'].add(key(u,True))
            g=groups[key(u,True)]; g['new'].add(u['user_id'])
            tomorrow=(date.fromisoformat(u['install_date'])+timedelta(days=1)).isoformat()
            if (u['user_id'],tomorrow) in activity: g['retained'].add(u['user_id'])
    for r in data['dwd_activity']:
        if start<=r['dt']<=end:
            present_keys['active'].add(key(r)); groups[key(r)]['active'].add(r['user_id'])
    for table,target,cohort_target in [('dwd_orders','gross','cohort_gross'),('dwd_refunds','refund','cohort_refund'),('dwd_ad_revenue','ad','cohort_ad')]:
        for r in data[table]:
            if table=='dwd_orders' and r['status'] not in ('paid','refunded'): continue
            if start<=r['dt']<=end:
                present_keys[target].add(key(r))
                g=groups[key(r)]; g[target]+=r['amount_cents']
                if table=='dwd_orders': g['paid'].add(r['user_id'])
            u=users.get(r['user_id'])
            if u and start<=u['install_date']<=end and 0<=(date.fromisoformat(r['dt'])-date.fromisoformat(u['install_date'])).days<7:
                groups[key(r,True)][cohort_target]+=r['amount_cents']
    for r in data['dwd_spend']:
        if start<=r['dt']<=end:
            present_keys['spend'].add(key(r))
            g=groups[key(r)]; g['spend']+=r['spend_cents']; g['installs']+=r['installs']
    rows=[]
    for k,g in groups.items():
        def ratio(a,b): return a/b if b else None
        values={'dau':len(g['active']),'new_users':len(g['new']),'pay_users':len(g['paid']),'pay_rate':ratio(len(g['paid'] & g['active']),len(g['active'])),'gross_pay':g['gross']/100,'refund_amount':g['refund']/100,'net_pay_revenue':(g['gross']-g['refund'])/100,'ad_revenue':g['ad']/100,'ad_spend':g['spend']/100,'cpa':ratio(g['spend']/100,g['installs']),'retention_d1':ratio(len(g['retained']),len(g['new'])) if (k if dimension=='dt' else end)<data_as_of else None,'roas_d7':ratio(g['cohort_gross']-g['cohort_refund']+g['cohort_ad'],g['spend']) if (date.fromisoformat(k if dimension=='dt' else end)+timedelta(days=6)).isoformat()<=data_as_of else None}
        # SQL group-by emits only groups occurring in that metric's fact(s).
        required={'dau':['active'],'new_users':['new'],'retention_d1':['new'],'pay_users':['gross'],'pay_rate':['active'],'gross_pay':['gross'],'refund_amount':['refund'],'net_pay_revenue':['gross','refund'],'ad_revenue':['ad'],'ad_spend':['spend'],'cpa':['spend'],'roas_d7':['spend']}[metric]
        present=any(k in present_keys[source] for source in required)
        if dimension is None or present: rows.append(dict(dimension=k,value=values[metric]) if dimension else dict(value=values[metric]))
    return sorted(rows,key=lambda r:str(r.get('dimension','')))

def read_dwd(warehouse):
    # Published warehouse connection, no metric SQL or Agent calls.
    tables=['dwd_users','dwd_activity','dwd_orders','dwd_refunds','dwd_ad_revenue','dwd_spend']
    with warehouse.read_snapshot() as view:
        return dict(zip(tables,view.query_many(['SELECT * FROM '+table for table in tables],timeout=60,max_rows=1000000,max_bytes=100000000)))
