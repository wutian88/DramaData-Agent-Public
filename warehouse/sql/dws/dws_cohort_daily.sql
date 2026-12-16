-- Generated representative Spark SQL; authoritative builder: warehouse/transforms.py
SELECT d.install_date,d.install_campaign_id AS campaign_id,d.install_channel_id AS channel_id,datediff(CAST(d.dt AS DATE), CAST(d.install_date AS DATE)) AS day_n,
    SUM(d.net_pay_cents) AS net_pay_cents,SUM(d.ad_revenue_cents) AS ad_revenue_cents
    FROM dws_user_daily d GROUP BY d.install_date,d.install_campaign_id,d.install_channel_id,datediff(CAST(d.dt AS DATE), CAST(d.install_date AS DATE));
