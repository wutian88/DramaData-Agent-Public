# M1 指标口径（由 YAML 自动生成）

简单聚合由YAML表达式/源表/过滤/日期策略直接编译；复杂指标使用显式验证策略引用，禁止描述与编译引用漂移。

金额单位为元。ROAS_D7 的七天包括安装日 day 0 至 day 6；数据截至日包含当天。退款按发生日，部分退款逐笔累计。

## dau — 日活跃用户

日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重

编译策略：{"kind": "aggregate", "date_column": "dt"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：跨日重新去重，不能加总每日用户数；日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重

## new_users — 新增用户

安装日期落入范围的用户数

编译策略：{"kind": "aggregate", "date_column": "install_date"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：跨日重新去重，不能加总每日用户数；安装日期落入范围的用户数

## retention_d1 — 次日留存率

安装 cohort 在安装次日有任一合法活动事件的用户数 / cohort 安装用户数；未成熟返回 NULL

编译策略：{"kind": "retention", "day": 1}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：分母0返回NULL；按本指标窗口和粒度计算，不平均每日比率；安装 cohort 在安装次日有任一合法活动事件的用户数 / cohort 安装用户数；未成熟返回 NULL

## pay_users — 付费用户数

日期范围内存在历史成功支付的用户重新去重，包含后续退款订单

编译策略：{"kind": "aggregate", "date_column": "dt"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：跨日重新去重，不能加总每日用户数；日期范围内存在历史成功支付的用户重新去重，包含后续退款订单

## pay_rate — 付费率

同一查询窗口和维度内，活跃用户中的付费用户去重 / 活跃用户去重；分子与活跃用户取交集

编译策略：{"kind": "active_payer_ratio", "numerator_metric": "pay_users", "denominator_metric": "dau"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：分母0返回NULL；按本指标窗口和粒度计算，不平均每日比率；同一查询窗口和维度内，活跃用户中的付费用户去重 / 活跃用户去重；分子与活跃用户取交集

## gross_pay — 付费总额

历史成功支付金额，paid 与 refunded 均计入；单位元

编译策略：{"kind": "aggregate", "date_column": "dt"}

跨期规则：按事件发生日加总，金额从整数分换算元

注意：整数分累加后换算元；支付与退款先分别聚合，防止多事实表关联放大

## refund_amount — 退款额

按退款发生日累加部分退款金额；单位元

编译策略：{"kind": "aggregate", "date_column": "dt"}

跨期规则：按事件发生日加总，金额从整数分换算元

注意：整数分累加后换算元；支付与退款先分别聚合，防止多事实表关联放大

## net_pay_revenue — 净付费收入

历史成功支付金额减退款发生日退款额；单位元

编译策略：{"kind": "net_difference", "gross_metric": "gross_pay", "refund_metric": "refund_amount"}

跨期规则：按事件发生日加总，金额从整数分换算元

注意：整数分累加后换算元；支付与退款先分别聚合，防止多事实表关联放大

## ad_revenue — 广告变现收入

广告变现收入，单位元

编译策略：{"kind": "aggregate", "date_column": "dt"}

跨期规则：按事件发生日加总，金额从整数分换算元

注意：整数分累加后换算元；支付与退款先分别聚合，防止多事实表关联放大

## ad_spend — 投流消耗

投放计划日期消耗，单位元

编译策略：{"kind": "aggregate", "date_column": "dt"}

跨期规则：按事件发生日加总，金额从整数分换算元

注意：整数分累加后换算元；支付与退款先分别聚合，防止多事实表关联放大

## cpa — CPA

投放计划日期消耗 / 归因安装数，单位元

编译策略：{"kind": "same_source_ratio"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：分母0返回NULL；按本指标窗口和粒度计算，不平均每日比率；投放计划日期消耗 / 归因安装数，单位元

## roas_d7 — ROAS_D7

安装 cohort 安装当天至第6天累计（净付费+广告变现）/ cohort 安装日投流消耗；不足7天返回 NULL

编译策略：{"kind": "cohort_roas", "gross_metric": "gross_pay", "refund_metric": "refund_amount", "ad_metric": "ad_revenue", "spend_metric": "ad_spend", "window_days": 7}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：分母0返回NULL；按本指标窗口和粒度计算，不平均每日比率；安装 cohort 安装当天至第6天累计（净付费+广告变现）/ cohort 安装日投流消耗；不足7天返回 NULL

## play_count — 播放量

合法play事件数，DWD按event_id去重；不是播放用户数

编译策略：{"kind": "aggregate", "date_column": "dt"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：合法play事件数，DWD按event_id去重；不是播放用户数；仅合成smoke验证，不代表生产或真实模型准确率

## unlock_rate — 解锁转化率

窗口播放用户与解锁用户交集/窗口播放用户；按天为同日交集，不是播放实例或跨日漏斗

编译策略：{"kind": "user_event_intersection_ratio", "denominator_event": "play", "numerator_event": "unlock"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：窗口播放用户与解锁用户交集/窗口播放用户；按天为同日交集，不是播放实例或跨日漏斗；仅合成smoke验证，不代表生产或真实模型准确率

## arpu — 活跃人均收入

合法play/complete/unlock活跃人群的同窗口净付费加广告收入/活跃人数，元/人

编译策略：{"kind": "active_population_revenue_per_user", "net_metric": "net_pay_revenue", "ad_metric": "ad_revenue"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：合法play/complete/unlock活跃人群的同窗口净付费加广告收入/活跃人数，元/人；仅合成smoke验证，不代表生产或真实模型准确率

## arppu — 付费人均收入

paid/refunded成功支付总额/去重成功付费用户，gross不扣退款，元/人

编译策略：{"kind": "ratio", "numerator_metric": "gross_pay", "denominator_metric": "pay_users"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：paid/refunded成功支付总额/去重成功付费用户，gross不扣退款，元/人；仅合成smoke验证，不代表生产或真实模型准确率

## ctr — 投放点击率

投放SUM(clicks)/SUM(impressions)，零曝光NULL，不能平均分组比率

编译策略：{"kind": "same_source_ratio"}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：投放SUM(clicks)/SUM(impressions)，零曝光NULL，不能平均分组比率；仅合成smoke验证，不代表生产或真实模型准确率

## retention_d7 — 七日留存率

安装后精确第7天合法活动用户/安装cohort人数；非dt组含未成熟成员则整组NULL

编译策略：{"kind": "retention", "day": 7}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：安装后精确第7天合法活动用户/安装cohort人数；非dt组含未成熟成员则整组NULL；仅合成smoke验证，不代表生产或真实模型准确率

## roi_d7 — 七日投资回报率

安装day0..6净付费加广告/对应投流消耗−1，即ROAS_D7−1；退款按发生日；零消耗NULL

编译策略：{"kind": "derived_offset", "base_metric": "roas_d7", "offset": -1}

跨期规则：跨日重新 DISTINCT；比率分别聚合分子分母后相除，禁止平均比率

注意：安装day0..6净付费加广告/对应投流消耗−1，即ROAS_D7−1；退款按发生日；零消耗NULL；仅合成smoke验证，不代表生产或真实模型准确率
