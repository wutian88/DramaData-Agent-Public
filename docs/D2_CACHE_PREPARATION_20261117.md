# 派生向量缓存离线准备与失败恢复

范围：合成数据、FakeEmbedding；没有发送模型请求，没有修改指标、权限、用量账本。Gemini 后端仍在独立会话的暂存目录。

## 根因与取舍

6469 块的首次 Qdrant 落盘与热服务的 30 秒启动时间共用同一条路径，超时终止可能留下部分 collection。再次打开必须拒绝该 collection，不能把不完整结果当作成功。

保留查询 5 秒、热启动 30 秒、向量 worker 512 MiB 上限。新增显式离线维护入口 agent.knowledge.cache，使用独立且有限的 120 秒准备时间，不进行自动重试或在线重建。这个维护时间并不是查询预算的扩大。

准备先在同级唯一 .preparing 目录内完成构建、关闭、重新打开并逐项校验 payload/vector；只有成功后才发布。准备失败保留失败现场；原缓存不动。覆盖既有派生缓存必须显式 --recover，原件改名为唯一 .backup 目录，不删除。发布失败时尝试恢复原件。

这是离线、停读者的目录重命名协议，不是支持并发读者切换的原子指针。崩溃若发生在两次 rename 之间，目标路径可能暂时缺失，需要人工从 backup 恢复或继续发布 preparing 目录。所有原件保留；不得声称无缝切换或断电原子性。在线查询不能与此命令同时进行。

调用方式：在工程目录使用既有 Python 环境执行 `-m agent.knowledge.cache --directory <已核验的版本目录> --target <该版本的Qdrant缓存路径> --dimensions 128`。目标已存在时还需 `--recover`，且先停止该缓存的读者。命令只消费已有 JSON 向量，没有任何云模型调用。

## 本机实际证据

- cache_prepare_red.log：新维护入口尚不存在时 3 项失败。
- cache_prepare_green.log：准备、失败不覆盖原件、显式恢复、已有持久化/超时回归共 6 项通过。之后另补发布失败回滚用例，由新完整门禁执行。
- cache_prepare_fullscale.log / .exit：实际 6469 块、128 维，原半成品留作备份，离线准备 exit 0。
- validation_benchmark_prepared.log / .json：重启后 5 次查询均 status=ok、degraded=[]，vector/validator 存活；耗时 506.162–773.156 ms。仅是这一规模、这台机器的工程观察，不代表真实向量效果或最坏情况保证。

完整门禁：见 FULL_MAKE_VERIFY_CACHE*。第一轮基础设施 Docker 未启动，保留失败日志，不计为测试 RED。后续结果以实际 SOURCE_END 和 exit 为准。

## Gemini 状态

独立会话保存的三次获准探测均返回 HTTP 400 FAILED_PRECONDITION，服务端明确说明来源地区不受支持。累计额度按未知用量保留 6144 tokens，不能按失败自动释放。没有有效向量，不能宣称接入成功或效果通过；本任务不再追加请求。
