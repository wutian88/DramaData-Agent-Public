-- Generated representative Spark SQL; authoritative builder: warehouse/transforms.py
WITH u AS (SELECT dt,SUM(active) AS dau,SUM(is_new) AS new_users,SUM(CASE WHEN gross_pay_cents>0 THEN 1 ELSE 0 END) AS pay_users,
    SUM(gross_pay_cents) AS gross_pay_cents,SUM(refund_cents) AS refund_cents,SUM(net_pay_cents) AS net_pay_cents,SUM(ad_revenue_cents) AS ad_revenue_cents FROM dws_user_daily GROUP BY dt),
    s AS (SELECT dt,SUM(spend_cents) AS spend_cents,SUM(installs) AS installs FROM dwd_spend GROUP BY dt),
    spine AS (SELECT dt FROM u UNION SELECT dt FROM s)
    SELECT d.dt,COALESCE(u.dau,0) AS dau,COALESCE(u.new_users,0) AS new_users,COALESCE(u.pay_users,0) AS pay_users,
    COALESCE(u.gross_pay_cents,0) AS gross_pay_cents,COALESCE(u.refund_cents,0) AS refund_cents,COALESCE(u.net_pay_cents,0) AS net_pay_cents,
    COALESCE(u.ad_revenue_cents,0) AS ad_revenue_cents,COALESCE(s.spend_cents,0) AS spend_cents,COALESCE(s.installs,0) AS installs,
    CASE WHEN u.dau>0 THEN 1.0*u.pay_users/u.dau END AS pay_rate,CASE WHEN s.installs>0 THEN 1.0*s.spend_cents/s.installs END AS cpa_cents
    FROM spine d LEFT JOIN u ON d.dt=u.dt LEFT JOIN s ON d.dt=s.dt;
