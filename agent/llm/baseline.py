"""Fixed schema-only Mock examples. No metrics catalog/template imports or gold."""

def baseline_sql(metric,start,end,dimension=None):
    if dimension: return None
    examples={
      'dau':('dwd_activity','COUNT(DISTINCT user_id)','dt',''),
      'new_users':('dwd_users','COUNT(DISTINCT user_id)','install_date',''),
      'pay_users':('dwd_orders','COUNT(DISTINCT user_id)','dt'," AND status = 'paid'"),
      'gross_pay':('dwd_orders','SUM(amount_cents) / 100.0','dt'," AND status = 'paid'"),
      'refund_amount':('dwd_refunds','SUM(amount_cents) / 100.0','dt',''),
      'ad_revenue':('dwd_ad_revenue','SUM(amount_cents) / 100.0','dt',''),
      'ad_spend':('dwd_spend','SUM(spend_cents) / 100.0','dt',''),
      'cpa':('dwd_spend','SUM(spend_cents) / 100.0 / NULLIF(SUM(installs),0)','dt',''),
    }
    if metric not in examples: return None
    table,expr,column,extra=examples[metric]
    return f"SELECT {expr} AS value FROM {table} WHERE ({column} BETWEEN '{start}' AND '{end}')"+extra
