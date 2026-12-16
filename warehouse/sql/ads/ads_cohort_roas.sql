-- Generated representative Spark SQL; authoritative builder: warehouse/transforms.py
WITH c AS (SELECT install_date,campaign_id,channel_id,SUM(CASE WHEN day_n BETWEEN 0 AND 6 THEN net_pay_cents+ad_revenue_cents ELSE 0 END) AS revenue_d7_cents FROM dws_cohort_daily GROUP BY install_date,campaign_id,channel_id)
    SELECT c.install_date,c.campaign_id,c.channel_id,COALESCE(s.spend_cents,0) AS cost_cents,c.revenue_d7_cents,
    datediff(CAST('2026-01-14' AS DATE), CAST(c.install_date AS DATE)) >= 6 AS mature,
    CASE WHEN datediff(CAST('2026-01-14' AS DATE), CAST(c.install_date AS DATE)) >= 6 AND s.spend_cents>0 THEN 1.0*c.revenue_d7_cents/s.spend_cents END AS roas_d7
    FROM c LEFT JOIN dwd_spend s ON c.install_date=s.dt AND c.campaign_id=s.campaign_id;
