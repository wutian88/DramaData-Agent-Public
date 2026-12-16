# 分层、发布与回补

数据全部为仿真数据，不代表真实业务部署。生产目标为 Spark 3.5.3 + Hive Metastore 3.1.3 + PostgreSQL 16.4 + 单 NameNode/DataNode HDFS 3.4.1。容器资源建议至少 6GB 内存、4 CPU、20GB 可用磁盘；首次通过make pull获取/构建镜像；Hive客户端从固定Hive镜像内打包并经断网验证，make up和运行流水线不下载依赖。此为开发单机配置，非高可用或生产安全集群。

## 命名与存储

- ODS：`ods_<version>` 数据库，HDFS `/warehouse/ods/<version>/<source>/dt=YYYY-MM-DD`。保存原始字段、重复和脏记录；增加 `_ingest_seq` 仅作为同批次首条去重的稳定排序依据。
- DWD/DWS/ADS：`snapshot_<version>` 数据库，HDFS `/warehouse/snapshots/<version>/<table>/dt=YYYY-MM-DD`；无 dt 的用户维度与 cohort 表按原有粒度保存。
- 本地 CI：独立 `ods/<version>/ods.duckdb` 与分区 Parquet；`snapshots/<version>.duckdb` 只包含清洗后的 DWD/DWS/ADS。
- 当前成功指针与每表/分区的发布记录在 `registry.sqlite`。其 `publish_registry` 保存 table_name（对应规范的 table）、dt、batch_id、status、published_at 和 version；quality_results 保存门禁结果。Agent 的连接不注册该表或 ODS。

## DWD 规则

1. 主键为空丢弃；数值无法转为整数、负数、日期无效、必填字段为空均丢弃。
2. 用户维度先清洗；孤立用户事件/订单/广告收入丢弃；无成功支付订单的退款丢弃；退款 user_id 从订单取得。
3. 活动类型限 play/complete/unlock；订单状态限 paid/refunded/failed。已退款订单仍有历史成功支付，gross 包含 paid/refunded；failed 不计 gross。
4. pay_time/refund_time 所在日必须等于 dt；退款按发生日，不回写原支付日。
5. 每个去重键取有效记录中首条；本地按输入顺序，Spark 按 ODS `_ingest_seq` 的 ROW_NUMBER。部分退款逐条保留，不按 order_id 去重。
6. 清洗前后数量及各规则命中数进入 build 报告。质量规则再检查唯一键、空值率、金额范围、日波动、累计退款不超过订单和分层对账。坏值清洗与门禁拒绝是不同机制；超过合法上限的正金额由门禁拒绝。

Spark 后端的 DWD 由 `warehouse/dwd_sql.py` 在原始 ODS 上执行 Spark SQL；本地 CI 以 `warehouse/clean.py` 实现同一规则。DWS/ADS 共用 `warehouse/transforms.py` SQL，区别只在日期函数。DWS 活动、订单、退款、广告收益先分别聚合 user+dt，再并入 spine，避免 1:N 放大。DWS 还包括剧日、计划日与 cohort day_n 收益；ADS 包括日大盘、剧榜、渠道日效果、cohort D7 ROAS。DAU 必须用 active，不能 COUNT 用户日 spine 全部行。

## 发布事务与读一致性

每次 build 写入全新不可变版本，质量与独立 Python 对账通过后，一个 SQLite 事务同时写所有发布记录并更新成功指针。失败记录保留，但不更新指针。进程在写完版本但提交指针前崩溃，只留下不可见孤立版本。批次重新运行覆盖相同逻辑分区值，产生新的物理版本；不复用正在服务的文件。相同输入的业务结果幂等，version/发布时间有意变化。

默认 lookback_days=3。M1 **实际全量重建快照**，覆盖所有回溯分区，包括超过 3 天的迟到记录；当前未实现只重算 3 天的增量性能优化。Spark 以 overwrite 写新版本的分区 Parquet，本地新建快照等价替换分区；并未对正在服务的表执行原地 INSERT OVERWRITE。build(raw=...) 接收完整当前原始批次，不是增量追加 API。

query 开始只捕获一次成功指针；旧快照保留不自动删除，运行中的读者可完成。API 使用 `read_snapshot()` 将答案数据与 data_as_of 固定到同一版本。data_as_of 是该快照最大业务日期，不代表所有外部来源已完整到达。

HDFS 构建使用 warehouse，查询使用独立 reader OS/Hadoop身份；成功版本由可信发布控制器封存为root:readers，reader可读但reader/writer均不可修改密封版本，reader不可读ODS/staging。查询worker不连接Hive Metastore，只读取固定发布路径并注册会话内临时视图；应用AST继续限制表、列、路径和预算。此为Hadoop SIMPLE模式，信任Docker/集群管理员；不声称Kerberos防冒充、独立Hive鉴权或网络级只读安全域。本地连接 read_only 且禁用 external access。HDFS 注册表在本机 SQLite，不能为多机分布式控制面提供共识。单机线程内串行构建；跨进程各建独立版本，SQLite 原子提交的最后成功者生效。
