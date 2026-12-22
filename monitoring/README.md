# 本地监控演示

在同一台机器运行 FastAPI、Prometheus 和 Grafana。配置仅用于本地合成数据演示。不要将端口暴露到公网。容器内的回环地址指向容器自己，本示例按宿主机进程配置。

## 1. 准备服务

按[主文档](../README.md)创建虚拟环境、安装依赖、构建本地合成数仓。以下命令在仓库根目录的不同 PowerShell 终端中执行，使用已安装的 Prometheus 和 Grafana。确保端口空闲，使用独立实例，避免更改既有数据源或看板。

```powershell
$env:LLM_MODE='mock'
$env:KNOWLEDGE_EMBEDDING='fake'
$env:STORAGE='local'
$env:ALLOW_DEMO_AUTH='1'
python -m uvicorn agent.api:create_app --factory --host 127.0.0.1 --port 8018
```

## 2. 验证配置并启动 Prometheus

将 prometheus 和 promtool 加入当前终端 PATH。Prometheus 每 2 秒抓取一次本机 /ops/metrics。

```powershell
promtool check config monitoring/prometheus/prometheus.yml
$tsdb=Join-Path $env:TEMP ("dramadata-prom-"+[guid]::NewGuid())
prometheus --config.file=monitoring/prometheus/prometheus.yml --web.listen-address=127.0.0.1:9090 --storage.tsdb.path="$tsdb"
```

打开 http://127.0.0.1:9090/targets 确认 dramadata-api 为 UP。[告警规则](prometheus/alerts.yml)检查近 30 秒 5xx 与 429 合计占比超过 10%、抓取失败及阶段 P95 超过 1 秒。2 秒抓取、2 秒规则评估和持续 2 秒的触发条件仅用于演示，不建议直接沿用到生产环境。未配置外部通知。

## 3. 启动独立 Grafana

把 GF_HOME 设为包含 bin 和 conf 的 Grafana 安装目录。下面的密码只供新建实例首次登录，在本机交互输入。不要把密码写入配置或提交到 Git。

```powershell
$env:GF_SERVER_HTTP_ADDR='127.0.0.1'
$env:GF_SERVER_HTTP_PORT='13099'
$env:GF_PATHS_DATA=Join-Path $env:TEMP ("dramadata-gf-"+[guid]::NewGuid())
New-Item -ItemType Directory -Path $env:GF_PATHS_DATA | Out-Null
$env:GF_PATHS_LOGS=Join-Path $env:GF_PATHS_DATA 'logs'
$env:GF_PATHS_PLUGINS=Join-Path $env:GF_PATHS_DATA 'plugins'
$env:GF_PATHS_PROVISIONING=(Resolve-Path monitoring/grafana/provisioning).Path
$env:DRAMADATA_DASHBOARDS=(Resolve-Path monitoring/grafana/dashboards).Path
$env:GF_SECURITY_ADMIN_PASSWORD=(Get-Credential -UserName admin -Message '设置本次演示密码').GetNetworkCredential().Password
try { & "$env:GF_HOME/bin/grafana-server.exe" --homepath="$env:GF_HOME" }
finally { Remove-Item Env:GF_SECURITY_ADMIN_PASSWORD -ErrorAction SilentlyContinue }
```

访问 http://127.0.0.1:13099/d/dramadata-ops ，使用本次设置的账号登录。数据源 UID 固定为 dramadata-prom；若手动导入[看板 JSON](grafana/dashboards/dramadata_ops.json)，需先创建相同 UID 的 Prometheus 数据源。

## 4. 发起查询并检查面板

在第四个终端向同一个 API 实例发送合成请求。启动后先等两次抓取，再运行两轮，确保速率窗口内有变化。

```powershell
$body=[Text.Encoding]::UTF8.GetBytes('{"question":"最近7天DAU是多少"}')
1..10 | ForEach-Object {
  Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8018/ask -ContentType 'application/json' -Headers @{Authorization='Bearer demo-admin'} -Body $body | Select-Object behavior
  Start-Sleep -Seconds 1
}
```

仅限本地演示身份。完成后用 Ctrl+C 停止各进程。

| 面板 | 读法 |
|---|---|
| Request Rate | 按路由和状态码显示每秒请求数，包含限流响应 |
| Error Rate | 5xx 和 429 占所有 HTTP 请求的比例，须同时确认目标在线 |
| Stage P95 | 过去一分钟各阶段耗时的第 95 百分位估计值，单位秒 |
| Stage P99 | 同一窗口的第 99 百分位估计值，单位秒。嵌套阶段不能直接相加 |
| Model Calls | 按结果统计模型调用速率 |
| Model Token Usage | 过去五分钟供应商报告的输入、输出用量增量 |

本地复核使用 Prometheus 3.17.0、Grafana 11.4.0 和公开仓 API 的隔离合成快照。promtool 通过，三条规则加载配置校验通过，抓取目标为 UP。已通过环境变量 DRAMADATA_DASHBOARDS 加载看板。通过 Grafana 数据源代理执行六条 PromQL 均成功，QPS 和错误率返回序列，P95 和 P99 各返回六个阶段。Mock 下最后两个面板无序列，不能由此推断真实模型调用量或成本。此前隔离演练单独验证过错误率告警触发和恢复，本次没有重演全部告警。
