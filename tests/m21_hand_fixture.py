"""Shared hand-calculated synthetic data; independent of Agent and metric compilers."""


def fixture():
    users=[dict(user_id='a',install_date='2026-01-01',install_channel_id='x',install_campaign_id='p'),dict(user_id='b',install_date='2026-01-01',install_channel_id='x',install_campaign_id='p'),dict(user_id='c',install_date='2026-01-02',install_channel_id='y',install_campaign_id='q')]
    events=[dict(user_id=u,dt=d,event_type=t,event_id=str(i)) for i,(u,d,t) in enumerate([('a','2026-01-01','play'),('a','2026-01-01','play'),('a','2026-01-02','unlock'),('b','2026-01-01','unlock'),('c','2026-01-02','play'),('a','2026-01-08','complete'),('c','2026-01-09','play')])]
    orders=[dict(user_id='a',dt='2026-01-01',amount_cents=1000,status='refunded'),dict(user_id='b',dt='2026-01-01',amount_cents=500,status='paid'),dict(user_id='c',dt='2026-01-02',amount_cents=800,status='failed')]
    return dict(dwd_users=users,dwd_activity=events,dwd_orders=orders,dwd_refunds=[dict(user_id='a',dt='2026-01-02',amount_cents=200)],dwd_ad_revenue=[dict(user_id='a',dt='2026-01-01',amount_cents=100),dict(user_id='c',dt='2026-01-02',amount_cents=200)],dwd_spend=[dict(channel_id='x',campaign_id='p',dt='2026-01-01',spend_cents=600,clicks=6,impressions=60),dict(channel_id='y',campaign_id='q',dt='2026-01-02',spend_cents=200,clicks=2,impressions=20)])
