-- Generated Spark SQL; authoritative builder: warehouse/transforms.py
WITH lines AS (
      SELECT campaign_id,channel_id,dt,SUM(spend_cents) AS spend_cents,SUM(installs) AS installs,
        0 AS gross_pay_cents,0 AS refund_cents,0 AS ad_revenue_cents
      FROM dwd_spend GROUP BY campaign_id,channel_id,dt
      UNION ALL
      SELECT install_campaign_id,install_channel_id,dt,0,0,SUM(gross_pay_cents),SUM(refund_cents),SUM(ad_revenue_cents)
      FROM dws_user_daily GROUP BY install_campaign_id,install_channel_id,dt
    )
    SELECT campaign_id,channel_id,dt,SUM(spend_cents) AS spend_cents,SUM(installs) AS installs,
      SUM(gross_pay_cents) AS gross_pay_cents,SUM(refund_cents) AS refund_cents,SUM(ad_revenue_cents) AS ad_revenue_cents
    FROM lines GROUP BY campaign_id,channel_id,dt;
