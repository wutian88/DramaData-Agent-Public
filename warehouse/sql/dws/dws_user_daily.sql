-- Generated Spark SQL; authoritative builder: warehouse/transforms.py
WITH lines AS (
      SELECT user_id,dt,1 AS active,COUNT(*) AS play_events,0 AS is_new,
        0 AS gross_pay_cents,0 AS refund_cents,0 AS ad_revenue_cents
      FROM dwd_activity GROUP BY user_id,dt
      UNION ALL
      SELECT user_id,dt,0,0,0,SUM(CASE WHEN status IN ('paid','refunded') THEN amount_cents ELSE 0 END),0,0
      FROM dwd_orders GROUP BY user_id,dt
      UNION ALL
      SELECT user_id,dt,0,0,0,0,SUM(amount_cents),0 FROM dwd_refunds GROUP BY user_id,dt
      UNION ALL
      SELECT user_id,dt,0,0,0,0,0,SUM(amount_cents) FROM dwd_ad_revenue GROUP BY user_id,dt
      UNION ALL
      SELECT user_id,install_date AS dt,0,0,1,0,0,0 FROM dwd_users GROUP BY user_id,install_date
    ), totals AS (
      SELECT user_id,dt,MAX(active) AS active,SUM(play_events) AS play_events,MAX(is_new) AS is_new,
        SUM(gross_pay_cents) AS gross_pay_cents,SUM(refund_cents) AS refund_cents,SUM(ad_revenue_cents) AS ad_revenue_cents
      FROM lines GROUP BY user_id,dt
    )
    SELECT t.user_id,t.dt,t.active,t.play_events,t.is_new,t.gross_pay_cents AS paid_amt,
      t.gross_pay_cents,t.refund_cents,t.gross_pay_cents-t.refund_cents AS net_pay_cents,t.ad_revenue_cents,
      u.install_date,u.install_channel_id,u.install_campaign_id,u.region
    FROM totals t JOIN dwd_users u ON t.user_id=u.user_id;
