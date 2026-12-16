-- Generated representative Spark SQL; authoritative builder: warehouse/transforms.py
WITH a AS (SELECT drama_id,dt,COUNT(*) AS play_events,COUNT(DISTINCT user_id) AS active_users FROM dwd_activity GROUP BY drama_id,dt),
    v AS (SELECT drama_id,dt,SUM(amount_cents) AS ad_revenue_cents FROM dwd_ad_revenue GROUP BY drama_id,dt),
    spine AS (SELECT drama_id,dt FROM a UNION SELECT drama_id,dt FROM v)
    SELECT s.drama_id,s.dt,COALESCE(a.play_events,0) AS play_events,COALESCE(a.active_users,0) AS active_users,COALESCE(v.ad_revenue_cents,0) AS ad_revenue_cents
    FROM spine s LEFT JOIN a ON s.drama_id=a.drama_id AND s.dt=a.dt LEFT JOIN v ON s.drama_id=v.drama_id AND s.dt=v.dt;
