# 表与字段字典

数据为仿真；业务日以 ISO 日期字符串保存，金额均为整数分，输出比率无单位。DWD 规范为检索与 SQL 权限目录的绑定接口。

## dwd_users

|字段|类型|中文说明|
|---|---|---|
|user_id|VARCHAR|用户标识|
|install_date|VARCHAR|安装日期，cohort 日|
|install_channel_id|VARCHAR|安装归因渠道，简化 last-touch|
|install_campaign_id|VARCHAR|安装归因计划，简化 last-touch|
|region|VARCHAR|地域|

## dwd_activity

|字段|类型|中文说明|
|---|---|---|
|event_id|VARCHAR|事件唯一标识|
|user_id|VARCHAR|用户标识|
|dt|VARCHAR|业务日期分区 YYYY-MM-DD|
|drama_id|VARCHAR|短剧标识|
|event_type|VARCHAR|行为 play/complete/unlock|
|ingest_time|VARCHAR|入湖时间，可晚于事件时间|

## dwd_orders

|字段|类型|中文说明|
|---|---|---|
|order_id|VARCHAR|订单唯一标识|
|user_id|VARCHAR|用户标识|
|amount_cents|BIGINT|金额，整数分|
|status|VARCHAR|paid/refunded/failed；前两者计 gross|
|pay_time|VARCHAR|成功支付或支付尝试时间|
|dt|VARCHAR|业务日期分区 YYYY-MM-DD|

## dwd_refunds

|字段|类型|中文说明|
|---|---|---|
|refund_id|VARCHAR|部分退款唯一标识|
|order_id|VARCHAR|订单唯一标识|
|user_id|VARCHAR|用户标识|
|amount_cents|BIGINT|金额，整数分|
|refund_time|VARCHAR|退款发生时间|
|dt|VARCHAR|业务日期分区 YYYY-MM-DD|

## dwd_ad_revenue

|字段|类型|中文说明|
|---|---|---|
|event_id|VARCHAR|事件唯一标识|
|user_id|VARCHAR|用户标识|
|drama_id|VARCHAR|短剧标识|
|amount_cents|BIGINT|金额，整数分|
|dt|VARCHAR|业务日期分区 YYYY-MM-DD|

## dwd_spend

|字段|类型|中文说明|
|---|---|---|
|campaign_id|VARCHAR|投放计划标识|
|channel_id|VARCHAR|投放渠道标识|
|dt|VARCHAR|业务日期分区 YYYY-MM-DD|
|spend_cents|BIGINT|消耗，整数分|
|installs|BIGINT|归因安装数|
|impressions|BIGINT|广告曝光数|
|clicks|BIGINT|广告点击数|

## 原始表与维度

原始用户 dim_user 在 dwd_users 基础上增加 dt=install_date。fact_play_event 在 dwd_activity 基础上增加 event_time（事件时间）；fact_refund 的 user_id 由 DWD 关联订单补齐。fact_order/fact_ad_revenue/fact_ad_cost 字段与对应 DWD 相同。

|表|原始字段|中文说明|
|---|---|---|
|dim_drama|drama_id,title,genre,dt|短剧、剧名、类型、快照日|
|dim_episode|episode_id,drama_id,episode_no,dt|集、所属剧、集序、快照日|
|dim_channel|channel_id,channel_name,dt|渠道、名称、快照日|
|dim_campaign|campaign_id,channel_id,campaign_name,dt|计划、渠道、名称、快照日|
|fact_settlement|settlement_id,drama_id,amount_cents,dt|分成结算单、剧、金额分、结算日；M1 不提供利润指标|

## 汇总层字段

- dws_user_daily：user_id+dt；active 为真实活动标记、play_events 为行为条数、is_new 为安装日标记；paid_amt/gross_pay_cents 为 gross 金额分、refund_cents 为当日退款分、net_pay_cents 为净收入分、ad_revenue_cents 为广告收益分；带 install_date/install_channel_id/install_campaign_id/region。
- dws_drama_daily：drama_id+dt；play_events、active_users、ad_revenue_cents。
- dws_campaign_daily：campaign_id+channel_id+dt；spend_cents、installs、gross_pay_cents、refund_cents、ad_revenue_cents。
- dws_cohort_daily：install_date+campaign_id+channel_id+day_n；net_pay_cents、ad_revenue_cents。day_n=0 为安装当日。
- ads_daily：dt；dau/new_users/pay_users、gross_pay_cents/refund_cents/net_pay_cents/ad_revenue_cents/spend_cents/installs、pay_rate、cpa_cents。每日去重数不可跨日相加。
- ads_drama_ranking：dws_drama_daily 字段加 revenue_rank，收益倒序、drama_id 升序决定并列次序。
- ads_channel_daily：channel_id+dt；spend_cents/installs/gross_pay_cents/refund_cents/ad_revenue_cents。
- ads_cohort_roas：install_date+campaign_id+channel_id；cost_cents/revenue_d7_cents/mature/roas_d7；day_n=0..6，未成熟或零消耗比率为 NULL。
