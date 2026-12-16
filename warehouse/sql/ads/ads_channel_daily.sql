-- Generated representative Spark SQL; authoritative builder: warehouse/transforms.py
SELECT channel_id,dt,SUM(spend_cents) AS spend_cents,SUM(installs) AS installs,SUM(gross_pay_cents) AS gross_pay_cents,SUM(refund_cents) AS refund_cents,SUM(ad_revenue_cents) AS ad_revenue_cents FROM dws_campaign_daily GROUP BY channel_id,dt;
