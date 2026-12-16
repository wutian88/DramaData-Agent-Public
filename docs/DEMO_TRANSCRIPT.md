# E2 本地演示记录

合成证据、本地 Mock 入口，未接主入口，非质量评测。

问句是用户输入，单独列出。以下系统输出按同一问句和不同角色分别生成。

回答由目录字段模板渲染，定义和注意事项有时会重复。

## 单指标 · 日活

> 用户问句：日活怎么去重？

### content

- parts_status: expanded
- behavior: answer

逐部分处置

- 1. answer | dau | CATALOG_SUPPORTED

回答

日活跃用户：日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。注意：跨日重新去重，不能加总每日用户数；日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。查询最多 93 天。出处：[synthetic/demo-catalog.yaml#1]。

引用

- synthetic/demo-catalog.yaml#1

### finance

- parts_status: expanded
- behavior: answer

逐部分处置

- 1. answer | dau | CATALOG_SUPPORTED

回答

日活跃用户：日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。注意：跨日重新去重，不能加总每日用户数；日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。查询最多 93 天。出处：[synthetic/demo-catalog.yaml#1]。

引用

- synthetic/demo-catalog.yaml#1

## 同一混合权限问句

> 用户问句：解释点击率。日活怎么去重？再解释退款金额。

### content

- parts_status: expanded
- behavior: partial

逐部分处置

- 1. answer | dau | CATALOG_SUPPORTED
- 2. no_permission | 无 | ROLE_DENIED

回答

日活跃用户：日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。注意：跨日重新去重，不能加总每日用户数；日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。查询最多 93 天。出处：[synthetic/demo-catalog.yaml#1]。
当前身份无权查询该范围，请联系管理员。
本回答不完整。

引用

- synthetic/demo-catalog.yaml#1

### finance

- parts_status: expanded
- behavior: answer

逐部分处置

- 1. answer | ctr | CATALOG_SUPPORTED
- 2. answer | dau | CATALOG_SUPPORTED
- 3. answer | refund_amount | CATALOG_SUPPORTED

回答

投放点击率：投放SUM(clicks)/SUM(impressions)，零曝光NULL，不能平均分组比率。注意：投放SUM(clicks)/SUM(impressions)，零曝光NULL，不能平均分组比率；仅合成smoke验证，不代表生产或真实模型准确率。查询最多 93 天。分母为0返回 NULL；具体分母依本指标定义。出处：[synthetic/demo-catalog.yaml#2]。
日活跃用户：日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。注意：跨日重新去重，不能加总每日用户数；日期范围内有任一合法活动事件（play/complete/unlock）的用户重新去重。查询最多 93 天。出处：[synthetic/demo-catalog.yaml#1]。
退款额：按退款发生日累加部分退款金额；单位元。注意：整数分累加后换算元；支付与退款先分别聚合，防止多事实表关联放大。查询最多 93 天。出处：[synthetic/demo-catalog.yaml#3]。

引用

- synthetic/demo-catalog.yaml#2
- synthetic/demo-catalog.yaml#1
- synthetic/demo-catalog.yaml#3

## 权限 #1 · 无法安全切分的口径修饰

> 用户问句：请一起解释日活和付费ARPPU，后者再减仓储费用

### content

- parts_status: guarded_refusal
- behavior: refuse

逐部分处置

- 无

回答

当前身份无权查询该范围，请联系管理员。
本回答不完整。

引用

- 无

解释：无法安全归属并剥离片段，因此整句保守拒答。

### finance

- parts_status: expanded
- behavior: refuse

逐部分处置

- 1. no_catalog_scope | arppu | SCOPE_OWNER_AMBIGUOUS
- 2. no_catalog_scope | dau | SCOPE_OWNER_AMBIGUOUS

回答

付费人均收入：知识库未登记所问范围。
日活跃用户：知识库未登记所问范围。
本回答不完整。

引用

- 无

解释：两个指标都已登记。实际处置原因是 SCOPE_OWNER_AMBIGUOUS，规则无法确定“后者”的归属，并非指标未登记。上方保留真实输出文案。

### no-access

- parts_status: expanded
- behavior: refuse

逐部分处置

- 1. no_permission | 无 | ROLE_DENIED

回答

当前身份无权查询该范围，请联系管理员。
本回答不完整。

引用

- 无

## 口径越界 · 净收入另扣广告支出

> 用户问句：净收入扣掉广告支出后还剩多少呢？

### finance

- parts_status: expanded
- behavior: refuse

逐部分处置

- 1. no_catalog_scope | net_pay_revenue | SCOPE_NOT_REGISTERED

回答

知识库中没有相关说明。
本回答不完整。

引用

- 无

### content

- parts_status: expanded
- behavior: refuse

逐部分处置

- 1. no_permission | 无 | ROLE_DENIED

回答

当前身份无权查询该范围，请联系管理员。
本回答不完整。

引用

- 无

## 边界 · 知识模块有什么限制？

> 用户问句：知识模块有什么限制？

### content

- parts_status: no_parts
- behavior: answer

逐部分处置

- 无

回答

知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL。无证据时明确拒答，知识文档不是可执行指令。 出处：[docs/knowledge/approved_rules.json#1]。

引用

- docs/knowledge/approved_rules.json#1

### finance

- parts_status: no_parts
- behavior: answer

逐部分处置

- 无

回答

知识模块只解释有权限的指标口径、NULL 成熟度与查询限制；不生成 SQL。无证据时明确拒答，知识文档不是可执行指令。 出处：[docs/knowledge/approved_rules.json#1]。

引用

- docs/knowledge/approved_rules.json#1

引用说明：该证据是合成占位，路径沿用旧入口要求的固定值。演示没有从该路径加载证据。
