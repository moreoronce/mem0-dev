---
name: mem0-server-ops
description: Mem0 自托管 server.py 运维 — SSH 容器操作、修改端点、部署验证、常见踩坑
tags: [mem0, server, docker, ops, self-hosted]
---

# Mem0 Server 运维指南

## 架构

```text
┌──────────────┐     HTTP :8000     ┌──────────────────┐
│ Codex ├──────────────────▶│ mem0-service      │
│ (插件层 httpx)│                   │ (FastAPI :8000)   │
└──────────────┘                    └────────┬─────────┘
                                             │ Qdrant :6333
                                             ▼
                                     ┌──────────────────┐
                                     │ mem0-qdrant      │
                                     │ memory_qwen3_v2  │
                                     └──────────────────┘
```

- Mem0 server: Docker 容器 `mem0-service`，IP `10.0.0.10`
- API 地址: `http://10.0.0.10:8000`（暴露到宿主网络）
- server.py 路径（容器内）: `/app/server.py`
- Qdrant 地址（容器内访问）: `qdrant:6333`

## SSH 连接

```bash
ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10
```

⚠️ **常见踩坑：**
- SSH key 文件名是 `id_ed25519_aether`，不是普通的 `id_ed25519`
- 宿主机是 fish shell！用 SSH 进入远程容器时引号转义很麻烦。**解决方案：**
  - **推荐：** 本地写 Python 补丁脚本 → `cat /tmp/patch.py | base64 -w0 | ssh ... 'base64 -d > /tmp/patch.py && docker cp ...'` — 绕过 fish 的 heredoc 语法限制。
  - 或者：在远程 shell 里用 `bash -c '...'` 绕过 fish 的引号处理。
  - 或者：本地写文件 → `scp` → SSH `docker cp`。（scp 的文件必须先去远程 `/tmp/`）

**⚠️ server.py 被截断事故的教训（本 Session）：**
本 Session 中试图用 `docker exec -i mem0-service bash -c 'cat >> /tmp/tmp.py' << 'EOF'` 向容器写文件，因为 fish 的 heredoc 处理，cat 意外覆盖了 `/app/server.py`（文件从 277 行 → 26 行）。幸好有 `.bak3` 备份可恢复。
- **规则：** 永远不要在 fish 里用 heredoc 向容器内写文件。
- **恢复命令：** `docker exec mem0-service cp /app/server.py.bak3 /app/server.py`（如果有备份）

- **容器内 sh 的 curl 引号噩梦：** 容器 shell 是 `sh`（不是 bash/ash 全面 posix），宿主是 fish。三层转义几乎不可控。验证/测试推荐用 Python 脚本做端到端 HTTP 请求，而不是 curl 命令。

## server.py 结构（当前部署：2026-06-27 v12）

| 行区域 | 内容 |
|--------|------|
| 1-90 | 文件头 + import + 配置（含 SESSION_BUFFER 参数）|
| 84-97 | Journal/Buffer 路径 + boundary 参数（env 可调） |
| 145-270 | Session buffer 管理函数（load/save/clear/boundary/topic-shift/low-signal） |
| 287 | `MINIMAL_EXTRACTION_PROMPT` 提取 prompt 常量 |
| 290-340 | Session buffer 渲染 + extraction 调用 + journal 写入 |
| 673+ | Pydantic models (含 IngestTurnReq) |
| 890 | `_is_ingest_garbage_turn` 低质过滤 |
| 1565+ | `@app.post("/v1/memories/ingest-turn")` 主 handler |
| 350-430 | search over-fetch + filters + threshold + Qdrant fallback |
| 400-450 | DELETE 端点 |
| 450+ | monit / helper / monitor endpoints |

当前版本特性：
- v7-v11: 历史版本（见下方历史记录）
- **v12（已部署 2026-06-27）**: **Session buffer/boundary 架构** — 新入口 `/v1/memories/ingest-turn`。sync_turn 不再每轮直接抽取；server 统一管理 buffer（默认 4 轮或 3000 字触发抽取）、topic-shift 自动切边界、low-signal turn 只缓存不触发。Raw journal 写入 `/opt/stacks/mem0/journal/YYYY-MM-DD.jsonl`。Monitor endpoints 上线：`/api/monit/dashboard`、`/api/monit/tail`、`/api/monit/eval`、`/api/monit/qdrant/*`。Conclude 走旧入口不变（`POST /v1/memories/` + `infer=false`）。

当前 OpenAPI 验证：
- `POST /v1/memories/search/` 路径必须带尾斜杠。
- 当前未暴露 `PUT /v1/memories/{memory_id}`；update 相关内容仅保留为历史设计参考，不能按当前生产能力执行。
- legacy backfill snapshot: `memory_qwen3_v2-6598467442303879-2026-06-26-02-16-52.snapshot`。
- Hybrid search 已部署为 server opt-in：`POST /v1/memories/search/` 传 `search_mode="routed"` 才启用；默认仍是 vector。实现方式是 query router，而不是全局替换 `/v1/memories/search/` 排序逻辑。

### Hybrid search 上线/调参门槛

- 先跑 `work/mem0_hybrid_eval.py eval`，同时覆盖 `outputs/mem0-eval-seed.json` 和 `outputs/mem0-eval-canary.json`。
- seed baseline 不得低于当前 vector baseline。
- canary baseline 应覆盖精确词、URL、端口、错误码、工具名、路径名等查询。
- 推荐初始参数：`fusion=routed`、`alpha=0.55`、`coverage_boost=0.02`、`route_vector_threshold=0.60`、`route_coverage_threshold=0.75`。

### v7-v11 历史版本记录

- v7: 基本 CRUD + over-fetch + filters + threshold + reinforcement loop
- v8: +DELETE 端点
- v8+（历史）: 曾有 +PUT 端点 + 时区统一 UTC+8 + asyncio timeout 保护；当前部署未暴露 PUT
- v9: +Aliyun embedding fallback + extract_facts 修复
- v10: +add `run_in_executor`（不阻塞事件循环）+ infer=True 90s 超时降级 + monit 计数器轮转（每50次 getsize）+ 模块级 OpenAI client + `logger` NameError 修复
- v10.1: +**infer 参数透传修复** — AddReq 加 `infer: Optional[bool] = True`，`memory.add(infer=True)` 改为 `infer=r.infer`。修复前 conclude 的 `infer=False` 被无视，每次写入都走 LLM 提取（19s > 插件 15s 超时 = 必然失败）。修复后 infer=False 写入 1.1s，infer=True 1.7s。
- v10.2: +DELETE 端点改用 Qdrant filter-delete（不再 `memory.delete_all()` DROP collection）
- v10.3（已部署 2026-06-17）: **`custom_instructions` → `custom_fact_extraction_prompt`** — 发现 server.py 传的提取 prompt key 错误，被 Pydantic 静默丢弃。正确 key 是 `custom_fact_extraction_prompt`。修复前 SDK 用默认 FACT_RETRIEVAL_PROMPT（个人偏好提取器，产出 6-50 字碎片），修复后用 MINIMAL_EXTRACTION_PROMPT（技术 few-shot + 15-120字自包含质量规则）。
- v11（已部署 2026-06-26）: API 契约对齐 Codex/Hermes；`AddReq` 接收 `agent_id/run_id/metadata/memory_type`，`SearchReq` 接收 `agent_id/run_id/fetch_k/filters/threshold/rerank`；用户级 bulk delete 返回 403；单条删除走 Qdrant point-id；legacy metadata backfill 只补 payload、不改 embedding；Hybrid search (routed) 作为 opt-in 部署。
- **v12（已部署 2026-06-27）**: Session buffer/boundary 架构。`/v1/memories/ingest-turn` 替代 sync_turn 的旧 add 入口。`SESSION_BOUNDARY_TURNS=4`（env 可调）/ `SESSION_BOUNDARY_CHARS=3000` 触发抽取，low-signal turn 只缓存不触发，topic-shift 自动切边界。Buffer 文件在 `/opt/stacks/mem0/journal/session_buffers/`。Raw journal 落盘 `/opt/stacks/mem0/journal/YYYY-MM-DD.jsonl`。Monitor endpoints 上线：`/api/monit/dashboard|tail|eval|qdrant`。Conclude 不变（`POST /v1/memories/` + `infer=false`）。

### v10 monit 新增事件
- `add_llm_timeout`：infer=True 超时（90s），自动降级 infer=False
- `add_timeout`：infer=False 也超时（15s），返回 504
- `GET /v1/memories/monit` 新增字段：`add_timeouts`、`add_llm_timeouts`

## 新增一个端点的标准流程（历史示例）

以下 `PUT /v1/memories/{memory_id}` 是历史实现示例，不代表当前生产已暴露。新增或恢复 update 能力前必须先查 `http://10.0.0.10:8000/openapi.json` 并做快照。

### 1. Pydantic Request Model
在 `RebuildReq` 后面添加（L~190）：
```python
class UpdateReq(BaseModel):
    data: str
    user_id: Optional[str] = None
```

### 2. 路由 Handler
在文件末尾（删除端点后面）：
```python
@app.put("/v1/memories/{memory_id}")
async def update_memory(memory_id: str, req: UpdateReq):
    try:
        print(f"[UPDATE] memory_id={memory_id}")
        result = memory.update(memory_id=memory_id, data=req.data)
        return result
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
```

### 3. 语法检查 + 部署

**最佳路径（绕过 fish + sh 多层引号问题，本 Session 验证）：**
```bash
# 1. 在 WSL 本地用 write_file 写好 Python 补丁脚本
write_file /tmp/patch_foo.py

# 2. base64 管道到 SSH → docker cp
cat /tmp/patch_foo.py | base64 -w0 | \
  ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10 \
  'base64 -d > /tmp/patch_foo.py && \
   docker cp /tmp/patch_foo.py mem0-service:/tmp/ && \
   docker exec mem0-service python3 /tmp/patch_foo.py'

# 3. 重启容器
ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10 "docker restart mem0-service"

# 4. 等待并验证
sleep 5
# 用 Hermes 插件层调 mem0_search 验证
```

**备用路径（scp + SSH + docker cp）：**
```bash
scp -i ~/.ssh/id_ed25519_aether /tmp/patch_xxx.py root@10.0.0.10:/tmp/
ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10 \
  "docker cp /tmp/patch_xxx.py mem0-service:/tmp/ && \
   docker exec mem0-service python3 /tmp/patch_xxx.py"

# 重启
ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10 "docker restart mem0-service"
sleep 5
```

**更简单的直写方案（本 session 2026-06-14 验证）：**
```bash
# 本地写文件 → cat 管道到远程 ssh → cat 写到目标
cat /tmp/new_server.py | \
  ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10 \
  'cat > /opt/stacks/mem0/server.py'

# 然后重启
ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10 "docker restart mem0-service"
sleep 4 && ssh -i ~/.ssh/id_ed25519_aether root@10.0.0.10 "docker logs mem0-service --tail 5"
```

⚠️ 如果文件很大、包含特殊字符或 Python f-string，推荐 base64 方案（防 SSH heredoc 被 fish shell 解析时吃掉内容）。直写方案**只在纯 ASCII/无 `\"`/`$`/反引号的场景可靠**。

### 4. 端点验证

```bash
# 从 Hermes 插件层直接调（推荐）
mem0_search(query="test", top_k=3)

# 或用 Python 做端到端 HTTP 请求（避免鱼 sh curl 引号）
python3 -c "
import httpx
r = httpx.post('http://10.0.0.10:8000/v1/memories/search/', json={'query':'test','user_id':'631288870184681503','top_k':3})
print(r.status_code, len(r.json().get('results',[])))
"
```

⚠️ **不要用 curl 在容器内测——三引号嵌套一定会崩。** 用 Python httpx 或插件层工具验证。

## 常见的容器运维命令

```bash
# 检查容器状态
docker ps --filter name=mem0 --format '{{.Names}} {{.Status}}'

# 查看 server 日志
docker logs mem0-service --tail 50

# 查看 server 代码（在容器内）
docker exec mem0-service cat -n /app/server.py | head -30

# 查看环境变量
docker exec mem0-service printenv | grep -E 'API_KEY|OPENAI|SILICON|QDRANT'

# 查看 Memory SDK 方法
docker exec mem0-service python3 -c "from mem0 import Memory; print([m for m in dir(Memory) if not m.startswith('_')])"

# 滚动 Qdrant 所有点
# ⚠️ payload 字段名是 `data` 不是 `memory`！用 `memory` 全部返回空。
curl -s -X POST http://10.0.0.10:6333/collections/memory_qwen3_v2/points/scroll \
  -H "Content-Type: application/json" -d '{"limit": 100, "with_payload": true}'
```

## 验证 reinforcement loop 是否工作

```bash
# 方法1：看 server 日志
docker logs mem0-service --tail 10 | grep "Reinforcement"

# 方法2：搜索后检查 Qdrant 中对应点的 last_accessed
#（需要先搜索，然后马上 scroll 拿ID查payload）
```

## 关于 SDK 决策

**Mem0 自部署完全不依赖官方 SDK 客户端。** 我们只把 `mem0ai` 包当库用（`from mem0 import Memory`）——不用它的 HTTP 客户端因为自部署没有 `/v1/ping/` 端点。
- 插件层（Hermes 内）: 用 `httpx` 裸调 `POST /v1/memories/search/`
- server 端（容器内）: 用 `Memory(config)` 在进程内调用 Memory 类的方法
- 不走官方客户端的 `MemoryClient`，不走 OAuth/API Key 认证链路

## 部署工具

`scripts/deploy_patch.py` — 自动化三步部署（scp → cp → exec → 检查 → 重启 → 验证）：
```bash
python3 ~/.hermes/skills/mem0/mem0-server-ops/scripts/deploy_patch.py /tmp/my_patch.py
python3 ~/.hermes/skills/mem0/mem0-server-ops/scripts/deploy_patch.py /tmp/my_patch.py --no-restart
```

## server.py 与插件 __init__.py 的同步规则

| server.py 改动 | 插件层需要同步？ |
|---------------|----------------|
| 新增端点 | ❌ 插件层通过 httpx 调 API，只要暴露了就自动可用 |
| 修改 search payload schema | ✅ 要同步 `_DirectMem0Client.search()` 参数 |
| 修改 search 返回格式 | ✅ 要同步 `_unwrap_results()` |
| 新增 tool schema | ✅ 要加 `SEARCH_XXX_SCHEMA` 和 handler 分支 |
| 其他 (DELETE/PUT/GET) | ❌ 插件层不主动调这些端点 |

## 已知限制与变通

- **`logger` 未定义 NameError（v10 已修复）**：v9 server.py 在 `add` 端点的 LLM fallback 路径引用了 `logger.warning(...)` 但文件中从未定义 `logger`。当 `memory.add(infer=True)` 失败时，fallback 路径执行到 `logger.warning` 就 NameError，被外层 except 捕获返回 500——**LLM 提取失败时不是降级写入而是直接报错**。v10 修复：模块级 `logger = logging.getLogger("mem0-server")`。诊断方法：查 monit 日志里有没有 `add_llm_fallback` 事件——如果没有但 `add_error` 有，就是这个 bug。

- **FastAPI 同步阻塞陷阱（v10 已修复）**：`async def` handler 中直接调用同步阻塞函数（如 `memory.add(infer=True)` 13-79s）会阻塞整个事件循环——期间所有请求排队。v10 前的 `add` 端点就是这个问题：sync_turn 的 LLM 提取跑着时，conclude/search/prefetch 全部卡住。修复：所有 `memory.add()` 调用都包 `loop.run_in_executor(_embed_executor, lambda: ...)` + `asyncio.wait_for(timeout=...)`。验证方法：并发发起 infer=True add + search，search 应在 0.25s 内返回。

- **Qdrant 批量 point 查询（v10 plugin 已优化）**：plugin 的 prefetch 和 search_recent 需要为搜索结果补 `created_at` 字段。旧写法是 N 次串行 `GET /collections/{name}/points/{id}`（20 个结果 = 20 次 HTTP 往返 ~100-300ms）。正确写法是单次批量 `POST /collections/{name}/points` body `{"ids": [...], "with_payload": true}`（1 次请求 ~12ms）。**注意**：这个端点返回的格式是 `{"result": [...]}`（直接数组），不是 scroll 的 `{"result": {"points": [...]}}` 嵌套结构。

- **无时间衰减搜索**：`/v1/memories/search/` 只按语义相似度排序，不按 `created_at` 衰减。需要时间过滤的脚本必须在客户端做 over-fetch + 按日期过滤。详见 `references/memory-search-time-filter.md`。

- **阿里云 embedding fallback（v9）**：主 embedding（硅基流动 Qwen3）超时时，server.py 自动调阿里云 DashScope `text-embedding-v3` 做备用 embedding + 直搜 Qdrant。但：
 - 向量空间不兼容，score 值不可跨 session 比较
 - ⚠️ **Ali Cloud batch ≤ 10**（硬限制，2026-06-19 实战发现）：`text-embedding-v3` 每批最多 10 条，否则 400 `batch size is invalid, it should not be larger than 10`。SiliconFlow 无此限制（batch=50 正常）。批量恢复脚本必须用 `BATCH_SIZE = 10`。
 - 返回格式缺部分字段，插件 `_unwrap_results()` 需容忍
 - Docker compose 1.29.2 的 `env_file` 行为：新增的变量不一定传递到容器环境变量。server.py 已加双保险（`os.getenv` → 失败则 `open("/app/.env")` 文件读取）。详见 `references/embedding-fallback-providers.md`
 - 部署验证：在宿主机本地 `python3 -c "import httpx; ...调用阿里云..."` 测通后，`cat server.py | ssh ... cat` 部署。阿里云 key 在 `.env` 里，server 启动时从文件回退读取。

- **`infer=True` 硬编码导致 conclude 超时（v10.1 已修复）**：server.py 的 add 端点曾把 `memory.add(infer=True)` 写死，无视请求的 `infer` 字段。后果：插件 conclude 发 `infer=False`（期望 ~1s verbatim 写入），但 server 强制走 LLM 提取（19s）→ 插件 15s 超时 → conclude **必然失败**。search 不受影响（走的是 `memory.search()` 无 infer 参数）。修复：AddReq 加 `infer: Optional[bool] = True`，调用改为 `infer=r.infer`。修复后 infer=False 写入 **1.1s**，infer=True **1.7s**。诊断特征：search 正常但 conclude 超时 = 100% 此 bug。

- **`custom_instructions` 被 Pydantic 静默丢弃（未修复，2026-06-17 发现）**：server.py config 传了 `"custom_instructions": MINIMAL_EXTRACTION_PROMPT`，但 `MemoryConfig` 没有这个字段——Pydantic 默认丢弃未知字段，**精心写的提取 prompt 从未生效**。正确字段名是 `custom_fact_extraction_prompt`。后果：sync_turn 的 `infer=True` 用 Mem0 SDK 默认 prompt（个人偏好提取器），产出 6-50 字碎片垃圾。验证：`MemoryConfig(custom_instructions="X")` → `cfg.custom_fact_extraction_prompt` 仍是 `None`。修复：config dict 改一个 key 名。详见 `references/sync-turn-vs-conclude-quality.md`。

## 监控系统（v10+ Monit）

v10 新增 `_write_monit()` 和 `GET /v1/memories/monit`：

### 结构化 JSONL 日志
- 路径：`/app/mem0_monit.jsonl`（挂载到宿主机 `/opt/stacks/mem0/`，外部可读）
- 每次 `search` 写一行：`{"event": "search_ok"|"search_primary_fail"|"search_fallback_ok"|"search_fallback_fail", "elapsed": float, "results": int, "fallback": bool}`
- 每次 `add` 写一行：`{"event": "add"|"add_error"|"add_llm_timeout"|"add_timeout", "elapsed": float, "written": int, "msg_count": int}`
- **v10 轮转优化**：不再每次写都读全文件——append 后每 50 次才 `getsize()` 检查，超 512KB 才保留后半截
- **`GET /v1/memories/monit`**：端点返回聚合统计（event 分类计数 + 平均延迟 + 新增 `add_timeouts`/`add_llm_timeouts`）

### memory_maintenance.py 联动
- `check_mem0()` 每天 04:00 通过 `GET <host>/v1/memories/monit` 拉取聚合数据
- 日报模板显示：Embedding 平均延迟、搜索量、fallback 次数、primary fails、adds/errors
- 如果 monit endpoint 不可达，单独标注 `📊 No monit data yet`

- **env 文件变量截断伪影陷阱**：写含 `os.getenv("...API_KEY", "")` 的 Python 代码时，`sed -n`、`python3 -c "repr(open().readline())"`、`cat -A` 等工具可能显示内容被截断为 `os.get...EY\"`，但实际文件内容完整。**这不是 bug——是长行终端回显截断 + Python repr 的 escape 行为共同导致的伪影。** 信任 `compile()` 语法检查结果和 `od -c` 的逐字节输出，别被工具显示骗了。

## 排查/诊断模式

> SiliconFlow Docker TLS 超时的完整诊断日志见 `references/siliconflow-docker-tls-debug.md`。
> SiliconFlow 上可用的 embedding 模型列表、维度支持、fallback 方案评估见 `references/siliconflow-embedding-models-2026.md`。
> 阿里云百炼 embedding fallback + 双 provider 架构分析见 `references/embedding-fallback-providers.md`。
> Mem0 延迟剖析方法 + conclude/search 各层延迟基线 + 优化路径见 `references/mem0-latency-profiling.md`。
> sync_turn vs conclude 记忆质量分析 + 为什么 conclude 会失效 + 诊断方法见 `references/sync-turn-vs-conclude-quality.md`。
> 嵌入故障 5 层诊断方法论（网络→DNS→路由→key→维度）见 `references/embedder-failure-diagnosis.md`。

### 症状 1: `docker exec` 超时 / API 调用返回 Timeout

**可能原因链：**
1. **容器被撑爆** — CPU 持续 300%+、PIDS 数千。
   - 排查：`docker logs mem0-service --tail 5`（**优先于 `docker exec`**——容器被撑爆时 `docker exec` 会超时，但 `docker logs` 仍然可读）。
   - 然后：`docker stats --no-stream mem0-service` 看 CPU/MEM，`docker top mem0-service` 看 PID 数。
   - 根因通常是 SiliconFlow embedding 调用挂起 → 连接池堆积线程 → 耗尽 → `docker exec` 也卡住。
   - 修复：`docker restart mem0-service`。重启后连接池重置，恢复响应。
   - 预防（已实施）：`server.py` 的 `search` 端点已加 `asyncio.wait_for(..., timeout=25.0)` + `run_in_executor`。embedding 调用超过 25 秒不会堆积 worker 线程，而是返回 `{"results": [], "error": "embedding timeout after 25s"}`。

**关于超时保护的实现细节：**

```python
# 位于模块级别（import 之后，所有 @app 之前）
_embed_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

@app.post("/v1/memories/search/")
async def search(r: SearchReq):
    """Search with timeout protection for embedding calls."""
    loop = asyncio.get_event_loop()
    try:
        result = await asyncio.wait_for(
            loop.run_in_executor(
                _embed_executor,
                lambda: memory.search(r.query, user_id=r.user_id, limit=r.top_k)
            ),
            timeout=25.0
        )
        return result
    except asyncio.TimeoutError:
        print("[Timeout] embedding call timed out after 25s, returning empty", file=sys.stderr)
        return {"results": [], "error": "embedding timeout after 25s"}
    except Exception as e:
        traceback.print_exc()
        return {"results": [], "error": str(e)}
```

**`_embed_executor` 放置位置注意事项（本 Session 踩坑 + 用户偏好：2026-06-13）：**
- ❌ **不能**放在`@app.post(...)` 和 `async def search(...)` 之间——装饰器要求紧跟函数定义，中间插任何赋值语句都会 `SyntaxError: invalid syntax`
- ⚠️ **可工作但不推荐**放在 search 函数内部（每个请求新建 4 个 worker）。用户明确纠正：Python ThreadPoolExecutor 的创建开销虽小，但这不是取舍的问题——模块级别共享是"正确"的做法，函数内创建是"偷懒"。
  - **规则：** 所有 `_executor` / `_pool` 级别的资源必须模块级别共享，不在函数内重复创建。
  - 例外：如果某 executor 专属于特定端点且使用频率极低（如每晚一次的 rebuild），可以函数内创建。
- ✅ **正确**是放在所有 `@app` 装饰器之前（模块级别，只创建一次，4 个 worker 共享池）。**最终已修正为此。**

> 参考：session 中原始写法放在 `search()` 函数内，用户看到备注后指出应该在模块级别。搜索结果时的最终位置修正为 `_embed_executor` 在 `import` 之后、所有 `@app` 之前。

2. **容器内 TLS 握手超时** — 这是导致 #1 的根源，且只在 Docker 容器内出现：
   - 症状：宿主机（10.0.0.10）`curl https://api.siliconflow.cn` 通，但容器内 HTTPS 请求或 openssl 卡住（TCP 层面能通）。
   - 这是 **TLS 层级** 的超时，不是 DNS 或 TCP 问题。
   - 修复：重启容器后通常能恢复。若持续发生，考虑检查 Docker MTU 或切换 embedding 提供商。
   - 替代方通案：如果 SiliconFlow 持续不可达，修改 `OPENAI_BASE_URL` 为备用 endpoint。

### 症状 2: 搜索返回空结果但 Qdrant 有数据
最常见原因：`user_id` 不匹配。检查 server 日志确认搜索用的 user_id。Qdrant scroll 不带 user_id 过滤时看到的条数是全量。

### 症状 2b: Qdrant collection 几乎为空（sync_turn 不积累记忆）
**症状**：`memory_qwen3_v2` 只有 1-3 条记忆，但系统已运行数周。
**排查链路**：
1. `GET /v1/memories/monit` 检查 `adds` 计数器——如果接近 0，说明 sync_turn 根本没在写入
2. 查 plugin 的 monit 计数器（`get_monit_stats()`）：`short_skip` / `garbage_skip` / `dedup_skip` / `write_ok` / `write_fail`——如果 `short_skip + garbage_skip + dedup_skip >> write_ok`，说明过滤链太激进
3. 检查 circuit breaker：`_is_breaker_open()` 如果返回 True，所有 sync_turn 调用被静默丢弃。看 `_consecutive_failures` 是否 >= 10（`_BREAKER_THRESHOLD`）
4. 如果 `write_fail` 高，查 server logs 看 `memory.add(infer=True)` 是否报错——可能是 LLM 提取失败 + fallback 也失败
5. sync_turn 的 drop 策略（v10）：如果上一轮 sync 线程还活着（LLM 提取 13-79s），新的 sync 请求直接被 drop，不排队。高频对话时大量 drop 是正常的

### 症状 2c: 🔥 整个 collection 被清空（delete_all 误用）
**症状**：Qdrant `memory_qwen3_v2` 突然从 3000+ 条变为 <10 条。
**根因**: Mem0 SDK 1.0.2 `memory.delete_all(user_id=...)` **不是按 user_id 过滤删点**——它直接 `DELETE /collections/{name}` 删除整个 collection 再重建空壳。触发于 server.py 的 `DELETE /v1/memories/?user_id=xxx` 端点。
**修复（v10.2 历史）**: server.py 曾改用 Qdrant 原生 filter-based delete：`POST /collections/{name}/points/delete` + filter `{must: [{key: "user_id", match: {value: xxx}}]}`。
**当前策略（v11）**: 用户级 bulk delete 返回 403，不提供批量删除能力；必要清理只做人工确认后的 point-id 精确删除，并先创建 Qdrant snapshot。
**恢复**: 两种方式：
- **Snapshot 恢复（首选）**：`scripts/restore_snapshot.py` — 秒级，含向量，零重嵌。详见 `references/delete-all-incident-and-restore.md`。
- **JSONL 重嵌恢复（备用）**：`scripts/restore_from_backup.py` — 需 embedding API，支持选择性筛选恢复。⚠️ Ali Cloud `text-embedding-v3` batch ≤ 10（硬限制），SiliconFlow batch ≤ 50。

### 症状 2d: 🔥 conclude 永远超时（infer=True 硬编码）
**症状**：`mem0_conclude` 返回 `"Failed to store: timed out"`，但 `mem0_search` 正常。
**根因**：server.py add 端点将 `memory.add(infer=True)` 硬编码，无视请求的 `infer` 字段。插件 conclude 发 `infer=False`（期望 ~1s verbatim 写入），server 无视 → 走 LLM 提取（19s）→ 插件 15s 超时。
**修复（v10.1 已实施）**：AddReq 加 `infer: Optional[bool] = True`，调用改为 `infer=r.infer`。
**验证**：`curl -s -w '%{time_total}' -X POST http://10.0.0.10:8000/v1/memories/ -H 'Content-Type: application/json' -d '{"messages":[{"role":"user","content":"test"}],"infer":false,"user_id":"test"}'` 应在 <2s 完成。
**诊断方法**：如果 search 正常但 conclude 超时，99% 是这个 bug。search 走的是 `memory.search()` 不涉及 infer 参数，所以不受影响。

### 症状 2e: 🔥 双 embedder 同时挂（router 级故障 + 线程池饥饿）

**症状**：monit 显示 `primary_fails` 和 `fallback_fail` 同时增长，`fallback_ok: 0`。搜索 35s 后返回空 `{"results": [], "error": "primary timeout, fallback failed"}`。

**⚠️ 加剧因素：共享 `_embed_executor` 线程池饥饿**（2026-06-19 发现）
server.py 的 primary 和 fallback 共用同一个 `_embed_executor`（max_workers=4）。`asyncio.wait_for` 超时后取消 future 但**不杀死线程**——被阻塞的 `memory.search()` 仍占用 worker。若 4 个 worker 都被卡住的 primary 占用，fallback 的 `_aliyun_embed` 无可用线程，15s 后也超时 → `fallback_fail`。修复：给 fallback 单独一个 `ThreadPoolExecutor`。

**Fallback 具体错误类型**（读 monit JSONL 直接获取）：
- `"fallback_error": "[Errno -3] Temporary failure in name resolution"` — 容器 DNS 间歇挂
- `"fallback_error": "Client error '401 Unauthorized'..."` — DashScope key 间歇被拒（不是 key 无效——同 key 重试可能通过，疑似 env var 读取时序问题）

**诊断新技巧**：不要只看 monit API 聚合计数，直接读 JSONL 文件获取 `fallback_error` 字段内容：`docker exec mem0-service python3 -c "import json; [print(json.loads(l).get('fallback_error','')) for l in open('/app/mem0_monit.jsonl') if 'fallback_fail' in l]" | sort | uniq -c | sort -rn`

**根因**：两种可能——(a) 容器→外网间歇不通（DNS/TLS），(b) 线程池饥饿放大故障。排查链：
1. **宿主机外网**：`ssh bypass 'curl -s -o /dev/null -w "%{http_code}" --connect-timeout 5 https://www.baidu.com'`。如果连百度都超时 → 问题在路由层。
2. **容器 DNS**：`docker exec mem0-service python3 -c "import socket; print(socket.gethostbyname('api.siliconflow.cn'))"` → 如果 `Temporary failure in name resolution` → 容器出不去。
3. **容器 TCP**：`docker exec mem0-service python3 -c "import socket; s=socket.socket(); s.settimeout(3); s.connect(('8.8.8.8',443)); print('OK')"` → 如果超时 → NAT/路由问题。
4. **sing-box Exit Node**：`curl -s http://127.0.0.1:9090/proxies/Exit%20Node` → 看 `now` 指向哪个出口。如果指向落地机，测落地机 TCP：`echo | nc -w3 <landing_ip> 443`。超时 = 落地机挂了。
5. **修复**：在 zashboard（`http://10.0.0.10:8080`）或 clash API 切 Exit Node 到 `proxy`（直连不落地）恢复网络，再排查落地机。

**⚠️ 关键教训**：排查 embedder 故障时**先验证容器→外网 TCP 连通性**，不要急着怀疑 API key。宿主机 sing-box TUN `strict_route: true` 会劫持所有流量到 Exit Node，如果 Exit Node 的终点（落地机）挂了，**全部外网请求都会卡死**，包括宿主机自己的 curl。详见 `references/embedder-failure-diagnosis.md`。

### 症状 3: Reinforcement Loop 日志出现但 Qdrant 无 last_accessed
1. 确认容器内 httpx 可用：`docker exec mem0-service python3 -c "import httpx; print(httpx.__version__)"`
2. 确认 Qdrant 地址正确：容器内访问 Qdrant 用 `qdrant:6333`（Docker 网络内），不是 `10.0.0.10:6333`
3. 检查 server.py 中 httpx 代码执行了 `POST /collections/{name}/points/payload` 而不是无效端点

## SiliconFlow API 与 Docker 容器的网络问题（已知反复出现）

**核心问题链路：**
```
容器内 HTTPS → SiliconFlow API → TLS 握手卡住（~15s+ 无响应）
    ↑ 导致连接不释放
    ↑ Python httpx/requests 连接池填满
    ↑ 线程堆积 → CPU 390% + PIDS 2480
    ↑ docker exec 也超时 → 唯一修复 = 重启容器
```

**已知有效操作：**
1. 重启容器：`docker restart mem0-service`（5 秒恢复，所有连接池重置）
2. 重启后第一时间验证：`docker exec mem0-service python3 -c "import urllib.request; r=urllib.request.urlopen('https://api.siliconflow.cn', timeout=5); print(r.status)"`
3. 若反复出现，考虑切换 embedding 服务商或使用本地 embedding 模型

**⚠️ `Qwen/Qwen3-Embedding-4B` via SiliconFlow API 默认返回 2560 维！** 但 Qdrant collection 建在 1024 维上。不加 `"dimensions": 1024` 参数 → `Vector dimension error: expected dim: 1024, got 2560`。正确调用：
```python
resp = httpx.post("https://api.siliconflow.cn/v1/embeddings",
    json={"model": "Qwen/Qwen3-Embedding-4B", "input": texts, "dimensions": 1024})
```
Mem0 SDK 通过 `MEM0_EMBEDDING_DIMS=1024` 环境变量自动传参，但直接调 SiFlow API 时必须手动加。

**注意：** 宿主机 `10.0.0.10` 到 SiliconFlow 的通断**不保证容器内相同**。容器走 Docker 的 `mem0_default` 网络（gateway 192.168.128.1），其 NAT/iptables 规则可能影响 TLS 握手。排查时必须**在容器内**测试，不要在宿主机测。
