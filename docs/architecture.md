# M1 数据链路

```mermaid
flowchart LR
  Simulator[固定种子仿真器] --> ODS[HDFS ODS 分区 Parquet]
  ODS --> DWD[Spark SQL DWD 清洗去重]
  DWD --> DWS[事实先聚合 DWS]
  DWS --> ADS[ADS 新版本]
  ADS --> Gate[YAML 质量 + 独立 Python 对账]
  Gate -->|成功| Registry[SQLite 原子发布指针]
  Gate -->|失败| Old[保持旧版本]
  Registry --> API[API 固定只读快照]
  API --> Guard[身份与 SQL AST 校验]
  Guard --> Read[Spark 查询已发布数据库]
```

HDFS 单节点持久卷、Postgres Metastore 持久卷、Spark driver 容器构成演示目标。DuckDB 仅用于无网络 CI。模拟器先生成完整 raw 批次；DAG 对模拟与构建任务建立依赖、重试和文件告警，构建任务内部按 ODS→DWD→DWS→ADS→质量→对账→发布顺序执行。阶段内部失败不会发布。当前并未实现各 SQL 子阶段独立 checkpoint 恢复，重试重建整个版本。

Spark/HDFS读写使用独立OS账号warehouse/reader。成功版本由发布控制器封存为root:readers，reader可读，reader和writer均不可改写/删除封存版本；reader不能读取ODS/staging。reader不连接Hive Metastore，只把固定已发布快照注册为内存临时视图。原生HDFS权限、实际取消、版本矩阵及API失败发布回退已在本轮集成测试验证。Hadoop SIMPLE模式仍信任Docker/集群管理员，不提供Kerberos身份防冒充；只读源码挂载不等于通用OS沙箱。详见DELIVERY.md与limits.md。
