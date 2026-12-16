# 粒度与关联规范（编写于转换 SQL 之前）

所有数据为固定种子的仿真数据。金额字段使用整数分。

|表|粒度、主键及去重键|合法关联|
|---|---|---|
|dim_user / dwd_users|一用户，user_id|用户到活动/订单/广告收入 1:N|
|dim_drama|一剧，drama_id|剧到集/活动 1:N|
|dim_episode|一集，episode_id|到剧 N:1|
|dim_channel|一渠道，channel_id|到计划/用户 1:N|
|dim_campaign|一计划，campaign_id|到用户/消耗 1:N|
|fact_play_event / dwd_activity|一事件，event_id|到用户/剧 N:1|
|fact_order / dwd_orders|一订单，order_id|到用户 N:1；到退款 1:N|
|fact_refund / dwd_refunds|一次部分退款，refund_id|到订单 N:1|
|fact_ad_revenue / dwd_ad_revenue|一次广告收益，event_id|到用户/剧 N:1|
|fact_ad_cost / dwd_spend|计划+日期，campaign_id+dt|到计划/渠道 N:1|
|fact_settlement|一笔结算，settlement_id|到剧 N:1|
|dws_user_daily|用户+日期|到用户 N:1|
|dws_drama_daily|剧+日期|到剧 N:1|
|dws_campaign_daily|计划+日期|到计划 N:1|
|dws_cohort_daily|安装日+计划+day_n|到计划 N:1|
|ads_daily|日期|已聚合大盘|
|ads_channel_daily|渠道+日期|渠道维度汇总|
|ads_cohort_roas|安装日+计划|未成熟 D7 返回 NULL|

禁止事实表直接相连；先各自聚合到共同粒度再关联。订单金额与退款金额分别聚合 user+dt，退款按发生日；不得订单 join 多笔退款后 SUM 订单金额。用户日 spine 包括安装、活动、支付和收益，DAU 只计算 active=1。不同日期的用户数不可相加。D7 定义安装日 day_n=0 到 6；data_as_of >= install_date+6 才成熟。回溯默认 3 天；当前 M1 为全量重建，覆盖回溯窗口且允许更久迟到数据修正，代价为计算量增加。
