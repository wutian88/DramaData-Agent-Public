"""Fact-safe SQL layers, executed by DuckDB in CI and Spark SQL on HDFS."""


def statements(dialect="duckdb", data_as_of="2026-01-14"):
    day_n = "datediff(CAST(d.dt AS DATE), CAST(d.install_date AS DATE))" if dialect == "spark" else "date_diff('day', CAST(d.install_date AS DATE), CAST(d.dt AS DATE))"
    maturity = f"datediff(CAST('{data_as_of}' AS DATE), CAST(c.install_date AS DATE)) >= 6" if dialect == "spark" else f"date_diff('day', CAST(c.install_date AS DATE), CAST('{data_as_of}' AS DATE)) >= 6"
    return {
    "dws_user_daily": """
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
    FROM totals t JOIN dwd_users u ON t.user_id=u.user_id
    """,
    "dws_drama_daily": """
    WITH a AS (SELECT drama_id,dt,COUNT(*) AS play_events,COUNT(DISTINCT user_id) AS active_users FROM dwd_activity GROUP BY drama_id,dt),
    v AS (SELECT drama_id,dt,SUM(amount_cents) AS ad_revenue_cents FROM dwd_ad_revenue GROUP BY drama_id,dt),
    spine AS (SELECT drama_id,dt FROM a UNION SELECT drama_id,dt FROM v)
    SELECT s.drama_id,s.dt,COALESCE(a.play_events,0) AS play_events,COALESCE(a.active_users,0) AS active_users,COALESCE(v.ad_revenue_cents,0) AS ad_revenue_cents
    FROM spine s LEFT JOIN a ON s.drama_id=a.drama_id AND s.dt=a.dt LEFT JOIN v ON s.drama_id=v.drama_id AND s.dt=v.dt
    """,
    "dws_campaign_daily": """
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
    FROM lines GROUP BY campaign_id,channel_id,dt
    """,
    "dws_cohort_daily": f"""
    SELECT d.install_date,d.install_campaign_id AS campaign_id,d.install_channel_id AS channel_id,{day_n} AS day_n,
    SUM(d.net_pay_cents) AS net_pay_cents,SUM(d.ad_revenue_cents) AS ad_revenue_cents
    FROM dws_user_daily d GROUP BY d.install_date,d.install_campaign_id,d.install_channel_id,{day_n}
    """,
    "ads_daily": """
    WITH u AS (SELECT dt,SUM(active) AS dau,SUM(is_new) AS new_users,SUM(CASE WHEN gross_pay_cents>0 THEN 1 ELSE 0 END) AS pay_users,
    SUM(gross_pay_cents) AS gross_pay_cents,SUM(refund_cents) AS refund_cents,SUM(net_pay_cents) AS net_pay_cents,SUM(ad_revenue_cents) AS ad_revenue_cents FROM dws_user_daily GROUP BY dt),
    s AS (SELECT dt,SUM(spend_cents) AS spend_cents,SUM(installs) AS installs FROM dwd_spend GROUP BY dt),
    spine AS (SELECT dt FROM u UNION SELECT dt FROM s)
    SELECT d.dt,COALESCE(u.dau,0) AS dau,COALESCE(u.new_users,0) AS new_users,COALESCE(u.pay_users,0) AS pay_users,
    COALESCE(u.gross_pay_cents,0) AS gross_pay_cents,COALESCE(u.refund_cents,0) AS refund_cents,COALESCE(u.net_pay_cents,0) AS net_pay_cents,
    COALESCE(u.ad_revenue_cents,0) AS ad_revenue_cents,COALESCE(s.spend_cents,0) AS spend_cents,COALESCE(s.installs,0) AS installs,
    CASE WHEN u.dau>0 THEN 1.0*u.pay_users/u.dau END AS pay_rate,CASE WHEN s.installs>0 THEN 1.0*s.spend_cents/s.installs END AS cpa_cents
    FROM spine d LEFT JOIN u ON d.dt=u.dt LEFT JOIN s ON d.dt=s.dt
    """,
    "ads_drama_ranking": "SELECT *, ROW_NUMBER() OVER (PARTITION BY dt ORDER BY ad_revenue_cents DESC,drama_id) AS revenue_rank FROM dws_drama_daily",
    "ads_channel_daily": "SELECT channel_id,dt,SUM(spend_cents) AS spend_cents,SUM(installs) AS installs,SUM(gross_pay_cents) AS gross_pay_cents,SUM(refund_cents) AS refund_cents,SUM(ad_revenue_cents) AS ad_revenue_cents FROM dws_campaign_daily GROUP BY channel_id,dt",
    "ads_cohort_roas": f"""
    WITH c AS (SELECT install_date,campaign_id,channel_id,SUM(CASE WHEN day_n BETWEEN 0 AND 6 THEN net_pay_cents+ad_revenue_cents ELSE 0 END) AS revenue_d7_cents FROM dws_cohort_daily GROUP BY install_date,campaign_id,channel_id)
    SELECT c.install_date,c.campaign_id,c.channel_id,COALESCE(s.spend_cents,0) AS cost_cents,c.revenue_d7_cents,
    {maturity} AS mature,
    CASE WHEN {maturity} AND s.spend_cents>0 THEN 1.0*c.revenue_d7_cents/s.spend_cents END AS roas_d7
    FROM c LEFT JOIN dwd_spend s ON c.install_date=s.dt AND c.campaign_id=s.campaign_id
    """}
