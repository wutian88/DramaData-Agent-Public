# DramaData Agent

短剧业务场景的数据问答与知识检索系统（个人工程项目，全部采用合成数据，非企业生产环境部署）。

系统结合确定性语义层、受控 Text-to-SQL、混合检索 RAG、四角色 RBAC 鉴权、Fail-Closed 会话/Trace/HITL 安全控制，以及 PostgreSQL/SQLite 双后端与 HDFS/Spark 分层数仓流水线，支持本地零外部模型成本离线运行与演示。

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

### 3. 启动本地 FastAPI 服务与 Streamlit 界面（合成仓库）
```bash
# 先构建本地合成数仓与知识库演示索引（全部使用合成数据，无需外网 API Key）
python -m warehouse.runner pipeline --profile smoke --storage local
python -m scripts.knowledge build --embedding fake --store data/knowledge_store

# 启动服务与前端
uvicorn agent.api:create_app --factory --host 127.0.0.1 --port 8018
streamlit run app/main.py
```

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

## 已知限制与声明

1. **合成业务数据**：项目内全部指标数据、表记录与文档语料均为公开展示与教学研究编写的合成数据，不涉及真实企业数据或线上生产流量。
2. **验证与评测边界**：
   - 公开展示仓在独立隔离虚拟环境中已完成 **`1641 passed, 35 skipped, 4 xfailed, 1 warning`**（`0 failed`）全量离线回归及 `scripts.public_showcase_demo` **6 链路闭环演示（`6/6`）**，均基于 `LLM_MODE=mock` 与确定性假嵌入运行。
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
