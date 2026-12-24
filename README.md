# DramaData Agent

面向短剧运营的智能问数与知识检索个人项目。使用合成数据，可在本地运行离线演示，无需模型 API Key。

例如，运营问「昨天新增用户是多少？」系统先确认用户是否有权查询，再检查指标依赖的分区是否已发布。数据完整时才计算人数；缺少必要分区时提示数据未就绪，避免把缺数误报成零新增。

[本地监控](monitoring/README.md) · [离线验证](#verify) · [并发压测](#load) · [验证边界](#limits)

---

## 核心架构与技术亮点

1. **受控问数与确定性 SQL 编译（Text-to-SQL）**
   - Live 模式通过 `agent/live_sql.py` 仅让大模型抽取受控 JSON 参数（指标、日期窗口、合法维度），移除模糊默认天数猜测（参数不清返回 `clarify`），**禁止模型直接生成裸 SQL**；
   - 由 `metrics/sql.py` 对 19 个 YAML 指标进行确定性 SQL 编译，并在执行前经 `agent/guard.py`（基于 `sqlglot` Spark AST 解析）校验单条 `SELECT`、禁止注释与非法集合操作、限制 AST 节点数/嵌套深度及日期字面量边界。

2. **混合检索 RAG 与按需血缘（`agent/knowledge/`）**
   - SQLite FTS5 按角色隔离虚表（`fts_{role}`）+ 向量检索（768 维 Embedding / Qdrant）检索前即按角色、文档状态及生效期过滤，经 RRF 融合并优先排序权威目录文档；
   - 融合后在 Python 侧二次复核权限不变式，触发违例即整次拒绝；
   - `agent/knowledge/lineage.py` 支持命中触发词后按指标+表+列三级 RBAC 渲染业务来源说明（无权限与无血缘输出逐字节一致）。

3. **全链路安全闭环（Session Auth / Trace / HITL / 运维签名）**
   - `agent/session_auth.py` + `agent/question_service.py`：历史会话续问在加锁、写库和调用模型前即校验 `policy_version` 与指标授权；失权或角色降级 Fail-Closed 返回 HTTP `403`（`SESSION_CONTEXT_FORBIDDEN`）并剥离 `trace_id`；
   - `agent/trace_auth.py`：回放 `/trace/{id}` 与 `/history` 时校验策略版本信封、`_history_scope`、双指标 `pair_plan` 与 `reference` 一致性，并对无主指标拒答执行严格白名单审计；
   - `agent/hitl.py` + `agent/application_state.py`：支持基于 `content_sha256` 的先鉴权后冲突（409）防重放幂等与 PG 会话并发/过期租约回收；`scripts/reclaim_expired_requests.py` 集成 HMAC 工单及 Ed25519 独立复核验签。

4. **双指标对比与多轮追问**
   - `/compare`（`agent/pair_route.py`、`agent/pair_planner.py`、`agent/pair_followup.py`）支持合法双指标并行工作流对照、独立知识库引用核验、看板展示、历史回放与 Excel 导出。

5. **数据新鲜度与质量检查**
   - 查询“昨天新增用户是多少”时，先鉴权，再按指标依赖核对快照和发布范围。缺少必要分区时提示数据未就绪，避免把不完整数据解释为零新增。空键、去重和行数异常按规则告警。
   - [数据质量测试](tests/test_freshness_quality_checks.py)覆盖首日分区缺失、历史窗口、零值、权限优先和双指标查询。可用 `python -m pytest -q tests/test_freshness_quality_checks.py` 单独验证。

6. **请求追踪与失败恢复**
   - 从响应头 `X-Request-ID` 关联结构化日志中的 `ask.stage`、`ask.data_check` 和 `ask.trace`。父阶段耗时包含子阶段，不宜直接相加。通过 [故障注入测试](tests/test_fault_injection_phase4.py) 查看模型限流、查询超时与检索降级场景。
   - 本地服务默认只允许回环地址抓取 `/ops/metrics`。配置 Prometheus 抓取后，可用以下 PromQL 查看各阶段最近五分钟的 P95 耗时（秒）。请求 ID 不作为指标标签。

```promql
histogram_quantile(0.95, sum by (le, stage) (rate(dramadata_stage_duration_seconds_bucket[5m])))
```

---

## 快速启动（离线 Mock / 合成演示）

> 环境要求：Python >= 3.11

```bash
python -m venv .venv
# Linux / macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-tested.txt -r requirements-knowledge.txt
```

<a id="verify"></a>

### 1. 运行全套离线测试
```bash
python -m pytest -q
```
> 若在 Windows 遇到 FAISS DLL 加载顺序问题，可执行：
> `python -c "import faiss, pytest; raise SystemExit(pytest.main(['-q']))"`

### 2. 运行公开展示闭环演示（RBAC / RAG / Text-to-SQL / Compare / Session 403 / HITL）
```bash
python -m scripts.public_showcase_demo
```

演示会自动检查 SQL 问数、知识引用、越权拒答、双指标对比、跨用户访问会话返回 403、人工审核工单权限。可对照[演示脚本](scripts/public_showcase_demo.py)中的断言查看预期行为。

### 3. 启动本地 FastAPI 服务与 Streamlit 界面（合成仓库）
```bash
# 先构建本地合成数仓与知识库演示索引（全部使用合成数据，无需外网 API Key）
python -m warehouse.runner pipeline --profile smoke --storage local
python -m scripts.knowledge build --embedding fake --store data/knowledge_store

# 在两个终端分别启动 API 和前端
uvicorn agent.api:create_app --factory --host 127.0.0.1 --port 8018
streamlit run app/main.py
```

本地 SQLite 应用状态库启用 WAL，连接使用 `synchronous=NORMAL`，以减少读写竞争和同步写入开销。系统崩溃或突然断电时，最近提交的事务可能丢失。对持久性要求更高时，可评估 `FULL` 或 PostgreSQL 状态后端。

---

## 验证结果与源码入口

历史版本 [c9bd08f](https://github.com/wutian88/DramaData-Agent-Public/commit/c9bd08fdf3b8a806bda8224a4549451cdb5c25b6) 在独立 Python 环境中完成离线回归，**1641 项通过、35 项跳过、4 项预期失败、0 项失败**，另有 1 条依赖弃用警告。

2026-12-23，[225f9db](https://github.com/wutian88/DramaData-Agent-Public/commit/225f9dbd3c2ac3e8d6815df5916ee36b5e8a30ca) 同步原子向量索引构建、检索初始化失败冷却、引用与降级可观测性及显式开启预热（`KNOWLEDGE_PREWARM` 默认关闭）修复及对应测试后，在独立环境中复跑全量离线回归：**1648 项通过、36 项跳过、4 项预期失败、0 项失败**（2 条依赖弃用警告，新增 1 项跳过因未设置本地隔离知识库路径），6 条 Mock 演示链路全部通过。测试使用合成数据和模拟模型，无法据此推算真实模型的问数准确率。

### 单独复核 HTTP 引用

2026-12-24 单独补跑了全量回归中跳过的同响应引用与权限测试。复用旧索引副本时检索不可用，日活回答缺少引用。用本仓脚本在新目录构建 fake 索引后，**1 项通过**。这次单测使用替代规划器，不调用真实模型，原全量统计保持不变。未配置含有效 `indexes-fake/CURRENT.json` 的知识库时该测试会跳过。

在仓库根目录使用 PowerShell，可在当前终端中复核。

```powershell
$env:KNOWLEDGE_STORE = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
$env:LLM_ALLOW_LIVE = "0"
$env:KNOWLEDGE_ALLOW_GEMINI = "0"
$env:KNOWLEDGE_ALLOW_PAID = "0"
python -m scripts.knowledge build --embedding fake --store $env:KNOWLEDGE_STORE
if ($LASTEXITCODE -ne 0) { throw "Index build failed" }
python -m pytest -q -rs tests/test_agt_next4_fixes.py::test_same_http_response_citation_matches_metric_and_permissions
```


| 想核对的问题 | 实现 | 可运行的测试 |
|---|---|---|
| 检索结果怎样合并？ | [RRF 融合](agent/knowledge/service.py#L339-L346)对每个候选在各路的贡献求和，每路贡献为 `1 / (k + 名次)`，[默认 k = 60](agent/knowledge/store.py#L15) | [知识检索](tests/test_knowledge_retrieval.py) |
| 能否把缺失分区当作零？ | [快照检查](warehouse/engine.py)与[问数拦截](agent/data_checks.py) | [首日缺失、真实零值与恢复](tests/test_freshness_quality_checks.py) |
| 角色变更后能否重放历史请求？ | [会话鉴权](agent/session_auth.py) | [会话权限回归](tests/test_session_authorization_e2_2c.py) |
| 如何定位超时？ | [阶段日志和指标](agent/observability.py) | [监控测试](tests/test_stage_monitor.py)与[故障注入](tests/test_fault_injection_phase4.py) |

## 隔离实库验证（2026-12-22）

在[公开版 1cf542a](https://github.com/wutian88/DramaData-Agent-Public/tree/1cf542a) 的隔离副本上，用合成数据连接本地真实组件。模型和嵌入仍使用离线模拟。以下是分组执行的结果，各组可能有重叠，不与离线测试数相加。

| 验证对象 | 结果 | 检查内容 |
|---|---|---|
| [PostgreSQL Stage 1](tests/test_stage1_dau_pg_pilot.py) | 8 项通过 | DAU 试点，先生成本地合成快照并映射到测试夹具路径 |
| [PostgreSQL Stage 2](tests/test_stage2_application_pg.py) 与 Qdrant | 13 项通过 | TLS 1.3 受信连接成功、非受信证书被拒；另做备份恢复，5 张表逐行一致 |
| 会话、追踪、人工复核、运维签名及展示 | 404 项通过，1 项跳过 | 含公开仓专属的 [1 项端到端展示测试](tests/test_public_showcase_demo.py)。跳过项仅适用于 SQLite 的原始文本列 |
| [HDFS/Spark 原生链路](scripts/hdfs_checks.py) | 10 项通过 | 流水线发布后按日期对账，预期和实际均为 193500 分，差额 0 分 |
| 质量、新鲜度、容错、监控、权限和 API | 91 项通过 | 包含缺失分区、真实零值与访问控制场景 |

**复现条件**：隔离测试使用独立容器名和卷，DataNode 容器内存设为 1536 MiB。Windows 下应先用 `git ls-files --eol '*.sh'` 确认工作区显示 `w/lf`。首次运行因 Hadoop 脚本为 CRLF 导致 NameNode 启动失败，转换为 LF 后通过。Stage 2 使用适配 Windows Docker Desktop 的独立运行脚本，未直接验证仓内 Linux 入口在 Windows 上的兼容性。隔离脚本和原始日志未随仓库发布。

**监控实测范围**：另一次本地隔离演练中，Prometheus 成功抓取指标，Grafana 数据源查询成功，核对了请求量、错误率、阶段 P95、阶段 P99、模型调用状态和 Token 用量六个面板。演练中观察到告警触发与恢复。现已提供[六面板 JSON](monitoring/grafana/dashboards/dramadata_ops.json)、[采集和告警配置](monitoring/prometheus/)及[本地启动指南](monitoring/README.md)。公开配置在独立实例中另行验证，Mock 下模型调用和 Token 两个面板可能无数据。

<a id="load"></a>

## 本地并发压测

**10 并发下，增加查询槽位和排队时间后，有效回答从每秒 40.27 次升至 53.60 次，成功请求 P95 也从 202 ms 增至 378 ms。** 在 50 并发下，同一调优配置仍有 558/750 次请求被限流。项目保留本地默认值 4 槽、0 ms 等待。

以下为研发期间的本地短时实验，未在公开提交上重新压测。Windows 11、Python 3.13.3、20 个逻辑处理器、单 worker、本地合成快照、Mock 模型。下表列出各配置的三轮合计请求数，QPS 为三轮均值 ± 样本标准差，P95 为各轮有效回答延迟的第 95 百分位数的均值。

| 并发 | 槽位 / 等待上限 ms | 有效回答 / 请求 | HTTP 429 | 有效率 | 有效 QPS | P95 ms |
|---:|---:|---:|---:|---:|---:|---:|
| 10 | 4 / 0 | 88/300 | 212 | 29.3% | 40.27 ± 3.40 | 202 |
| 10 | 4 / 200 | 180/300 | 120 | 60.0% | 45.93 ± 3.42 | 250 |
| 10 | 8 / 200 | 300/300 | 0 | 100.0% | 53.60 ± 0.89 | 378 |
| 30 | 4 / 0 | 73/450 | 377 | 16.2% | 38.47 ± 0.96 | 241 |
| 30 | 4 / 200 | 73/450 | 377 | 16.2% | 35.31 ± 4.32 | 339 |
| 30 | 8 / 200 | 156/450 | 294 | 34.7% | 45.47 ± 3.80 | 497 |
| 50 | 4 / 0 | 91/750 | 659 | 12.1% | 35.10 ± 2.16 | 303 |
| 50 | 4 / 200 | 101/750 | 649 | 13.5% | 34.45 ± 5.05 | 422 |
| 50 | 8 / 200 | 192/750 | 558 | 25.6% | 44.66 ± 3.34 | 620 |

### 如何按相同口径做对照实验

1. 按上文启动本地 API。每轮配置启动前设置 `MAX_CONCURRENT_QUERIES` 和 `QUERY_QUEUE_WAIT_MS`，保持数据快照、身份和模型模式一致。
2. 对 `POST /ask` 循环发送「付费总额」「最近7天日活跃用户，按渠道」「昨天新用户数」。先用同一快照独立计算预期值。每组配置预热 12 次，再分别用 10、30、50 个并发客户端发送 100、150、250 次请求，每档重复 3 轮。
3. 仅当 HTTP 200、`behavior=answer` 且指标与结果值匹配时计入有效回答。每轮有效回答数除以整轮耗时得到有效 QPS。单独记录 429 和其他错误，不能将快速拒绝计入成功吞吐。

共 4500 次请求，其中 1254 次有效、3246 次限流。三道固定题和短时间窗口只能说明本机限流与延迟的取舍。压测脚本和逐请求日志未随公开仓发布，以上步骤供复核实验设计。

---

## 目录说明

- `agent/`：FastAPI 入口、路由、状态协调、SQL 守卫、会话/Trace/HITL 鉴权、双指标对比与 `knowledge/` 混合检索模块
- `metrics/`：19 个合成短剧业务指标目录（`m1.yaml`）与确定性 SQL 编译
- `warehouse/`：DWD/DWS/ADS 分层 ETL、Spark 后端适配与只读发布快照管理
- `app/`：Streamlit 交互界面与 403 会话重置状态处理
- `scripts/`：演示、离线校验、运维过期回收（`reclaim_expired_requests.py`）入口
- `infra/`：PostgreSQL、Qdrant TLS、Hadoop/Hive/Spark Docker Compose 配置
- `eval/`：合成评价工具、对比核验与 `rag_dev/` 开发集诊断评测器
- `tests/`：离线单元测试与集成测试

---

<a id="limits"></a>

## 已知限制与声明

1. **合成业务数据**：项目内全部指标数据、表记录与文档语料均为公开展示与教学研究编写的合成数据，不涉及真实企业数据或线上生产流量。
2. **验证与评测边界**：
   - 实库结果仅适用于上述隔离环境。公开提交 `225f9db` 未独立执行真实模型端到端效果验收。
   - 如需接入真实模型或外部向量服务，须自行配置本地 API Key 并显式开启相关开关；不得将公开仓离线通过率包装为真实模型效果或生产环境指标。
3. **可选依赖环境与 HDFS/Spark `datanode` 内存覆盖建议**：
   - 完整 PostgreSQL + Qdrant TLS 集成测试及 HDFS/Spark 原生集成测试需在启动对应 Docker 服务并设置隔离环境变量后运行，未启用时相关用例按环境条件自动跳过（`35 skipped`）。
   - 在较高内存宿主机（如 16GB+ Docker Desktop）运行 HDFS/Spark 原生门禁时，默认 `infra/docker-compose.yml` 中 `datanode`（`mem_limit: 768m`、未设置 `HADOOP_HEAPSIZE_MAX`）可能在突发并发读写下触发 `OOMKilled (137)` 与 `BlockMissingException`。建议使用额外 compose override 文件为其显式限制堆与容器内存：
     ```yaml
     services:
       datanode:
         environment:
           HADOOP_CONF_DIR: /config
           HADOOP_HEAPSIZE_MAX: "256"
           HDFS_DATANODE_OPTS: "-Xms128m -Xmx512m"
         mem_limit: 1536m
     ```
4. **单进程同会话锁**：FastAPI 内存级 `ActiveSessions` 互斥锁仅在单进程内生效；多实例场景依赖 PostgreSQL 运行态 `app_state.requests` 部分唯一索引保障互斥与租约回收。

---

## 许可证与第三方资产说明

- **本项目源码**：当前仓库未附带或授予通用开源 `LICENSE`（版权所有 / All Rights Reserved），仅用于个人工程展示与技术交流参考，未经作者书面许可不得用于商业分发或重新授权。
- **第三方依赖与基础镜像**：`requirements-tested.txt`、`requirements-knowledge.txt` 与 `infra/` 中引用的开源软件、Python 第三方库及 Docker 基础镜像均归其各自版权方所有，并受对应上游开源许可证约束。
