-- Generated representative Spark SQL; authoritative builder: warehouse/transforms.py
SELECT *, ROW_NUMBER() OVER (PARTITION BY dt ORDER BY ad_revenue_cents DESC,drama_id) AS revenue_rank FROM dws_drama_daily;
