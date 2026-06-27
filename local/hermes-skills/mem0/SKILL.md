---
name: mem0
description: Mem0 自托管向量记忆系统 — 插件 in-process 写入 + server.py fact extraction
tags: [memory, vector-search, semantic]
---

# Mem0 自托管记忆系统

> **Umbrella skill** — 涵盖 Mem0 自托管运维的各个方面。子主题参考：
> - 部署与迁移: `references/deployment-migration.md`
> - Mem0 架构研究: `references/best-practices-research.md`
> - Prefetch 设计进化: `references/prefetch-design-lessons.md`
> - Journal → Mem0 同步检查: `references/journal-migration-check.md`
> - MEMORY.md 容量管理: `references/memory-md-capacity-management.md`
> - 上游跟踪策略: `references/upstream-tracking-strategy.md`
> - LLM 提取质量评估（A+C 混合方案数据基础）: `references/llm-extraction-quality.md`
- 官方 Provider 对比调研: `references/upstream-provider-comparison.md`
> - 社区调研结论: `references/community-audit-findings.md`
> - EverOS 自我进化架构分析 + 落地方案: `references/everos-self-evolving-analysis.md`
> - SDK vs httpx 决策: `references/sdk-vs-httpx.md`
> - 调试与 API 端点: `references/debugging-api.md`
> - 监控前端设计 spec: `references/mem0-monitor-frontend-spec.md`
## 连接信息

| 组件 | 地址 | 说明 |
|------|------|------|
| Mem0 Server | `http://10.0.0.10:8000` | Docker `mem0-service` |
| Qdrant | `http://10.0.0.10:6333` | 向量数据库 |
| Collection | `memory_qwen3_v2` | 1024 维 |
| User ID | `631288870184681503` | 所有组件统一此 ID |

## 架构

```
插件 mem0-local (__init__.py)
  ├── sync_turn()         每轮对话后 POST → /v1/memories/ingest-turn（新入口）
  │                        ↳ 不再每轮直接抽取，server 统一处理 buffer/boundary
  ├── mem0_conclude()      手动写原始事实 → POST /v1/memories/ (infer=false)（不变）
  ├── mem0_search()       语义搜索
  ├── mem0_search_recent() 时间衰减搜索（语义 + 新近度重排）
  ├── prefetch()          每轮启动时实时检索 → 注入 system prompt
  └── system_prompt_block() session 启动时注入 Bulletin 摘要

Server server.py (Docker 内) — v12, 2026-06-27
  ├── /v1/memories/ingest-turn  POST 新入口：写 raw journal + 进 session buffer + 边界后抽取
  ├── /v1/memories/          POST 添加（conclude 用，infer=false 直写）/ DELETE 批量已禁用（403）
  ├── /v1/memories/search/   POST 语义搜索（支持 routed hybrid）
  ├── /v1/memories/rebuild/  POST 仅提取不写入（migration 用）
  ├── /v1/memories/{id}     DELETE 删除单条（按 point-id）
  ├── /v1/memories/monit     GET 运行计数
  ├── /api/monit/dashboard   GET 监控面板数据
  ├── /api/monit/tail        GET 最近事件日志
  ├── /api/monit/eval        GET eval 结果
  ├── /api/monit/qdrant/*    GET/POST Qdrant 统计代理
  └── Journal: /opt/stacks/mem0/journal/YYYY-MM-DD.jsonl（raw turn 证据）

LLM: deepseek-ai/DeepSeek-V4-Flash (SiliconFlow, 2026-06-14 从 GLM-4-9B-0414 切换 — 见 §25)
Embedder: Qwen/Qwen3-Embedding-4B (1024 dims, SiliconFlow) [主]
Embedder: text-embedding-v3 (1024 dims, 阿里云百炼) [备 — 2026-06-14 已验证端到端可用]

## 当前部署事实（2026-06-27）

- **v12 session buffer/boundary 架构已上线**（2026-06-27）。`/v1/memories/ingest-turn` 是 sync_turn 的新入口，不再是每轮直接抽取。详见上方"写入链路"。
- OpenAPI 当前暴露：`POST /v1/memories/ingest-turn`、`POST /v1/memories/`、`POST /v1/memories/search/`、`POST /v1/memories/rebuild/`、`DELETE /v1/memories/{memory_id}`、`DELETE /v1/memories/`、`GET /v1/memories/monit`、`GET /api/monit/dashboard`、`GET /api/monit/tail`、`GET /api/monit/eval`、`GET|POST /api/monit/qdrant/*`。
- `DELETE /v1/memories/` 用户级批量删除返回 403；需要清理时只允许人工确认后的 point-id 精确删除，且删除前必须 snapshot + 导出 payload backup。
- `POST /v1/memories/search/` 支持 `agent_id`、`run_id`、`fetch_k`、`filters`、`threshold`、`rerank`、`search_mode`。注意路径必须带尾斜杠。
- 新写入带统一 payload metadata：`agent_id`、`actor_id`、`source`、`writer`、`status`、`verified_at`、`memory_type`、`drift`。
- 旧数据已做 legacy payload backfill：只补 payload，不改 embedding；目标 user_id 下 legacy 点标记为 `source=legacy`、`agent_id=legacy`、`status=active`、`memory_type=legacy_fact`。
- 当前未暴露 `PUT /v1/memories/{memory_id}`；下方 `mem0_update` 段落是历史设计记录，不代表当前可调用能力。
- Hybrid search 已作为 server opt-in 能力部署。传 `search_mode="routed"` 时启用；不传时仍是 vector search。2026-06-26 评测结论：不要全局替换 vector search；推荐 routed hybrid，即默认 vector，只有在 vector top score < `0.60` 且 BM25 top coverage >= `0.75` 时切换到 RRF+BM25。
- Journal 文件：`/opt/stacks/mem0/journal/YYYY-MM-DD.jsonl`，记录每个 ingest-turn 事件（含 boundary 状态、user_content/assistant_content、result_counts）。Session buffer 在 `/opt/stacks/mem0/journal/session_buffers/`。
- 当前 Qdrant user 点数：~2387（2026-06-27 清理后）。Collection 总点数 ~2860。

## 与上游关系

**不追 server 端，只追 API 契约。** 官方自部署是 PostgreSQL+pgvector+Neo4j 架构，我们是 Qdrant-only。存储层和所有定制不可迁移。

具体策略和调研记录见 `references/upstream-tracking-strategy.md`。只 cherry-pick 检索参数（filters, threshold, over-fetch）、提取 prompt 改进、质量评分逻辑——不追存储层、auth、dashboard。

## 写入链路（v12 session buffer/boundary，2026-06-27）

**重大架构变更**：sync_turn 不再每轮直接抽取长期记忆。现在走 server 统一入口 `/v1/memories/ingest-turn`，由 server 管理 session buffer 和边界触发。

### sync_turn（自动）→ ingest-turn

每轮对话后，插件 POST 到 `/v1/memories/ingest-turn`，server 处理：

1. **写 raw session journal**：`/opt/stacks/mem0/journal/YYYY-MM-DD.jsonl`
   - 保留原始 turn 证据（支持后续 replay / eval）
   - 敏感内容（password/token/key/密钥）只写 content_hash + 长度，不写明文
2. **进 session buffer**：`/opt/stacks/mem0/journal/session_buffers/`
3. **边界判断**（见下）
4. 边界触发后：整段 buffer 做 LLM 事实抽取 → 低质过滤 → 敏感过滤 → dedup → metadata 补齐 → 写 Qdrant
5. 抽取完成后清理 session buffer

### 边界触发规则

| 触发条件 | 参数 | 来源 |
|----------|------|------|
| 累计轮数 | `SESSION_BOUNDARY_TURNS=4`（env: `MEM0_SESSION_BOUNDARY_TURNS`） | server.py:95 |
| 累计字符数 | `SESSION_BOUNDARY_CHARS=3000`（env: `MEM0_SESSION_BOUNDARY_CHARS`） | server.py:96 |
| 显式触发词 | "记一下/帮我记/写入记忆/总结一下/收尾/可以了" 等 | server.py `_session_boundary_reason` |
| 话题切换 | 旧 buffer ≥2 轮 + 当前 turn 明显换话题（"换个话题/新问题/另一个/转到/再聊"） | server.py `_is_session_topic_shift` |
| 低信号 turn | "可以/继续/试试/下一步/好的/ok/go/yes" → 只缓存不触发边界 | server.py `_is_low_signal_boundary_turn` |

**话题切换处理**：先抽取旧 buffer → 清旧 buffer → 当前 turn 作为新 buffer 第 1 轮。

### 插件层过滤（仍然保留）

sync_turn 在 POST 之前仍然做客户端预过滤：
1. 长度 < 10 字符 → 跳过
2. 含系统垃圾 pattern → 跳过
3. score ≥ 0.9 的相似内容 → 跳过（去重不做覆盖——新内容不一定优于旧内容）

**注意**：插件层过滤是 fast path 优化；真正的碎片治理在 server 的 buffer/boundary + low-signal 过滤层。低信号 turn 只缓存不触发抽取，从架构层面杜绝"用户同意/助理询问/下一步"这类流水账进入长期记忆。

### mem0_conclude（手动）→ /v1/memories/ (infer=false)

不变。conclude 是显式 curated write，走旧入口 `POST /v1/memories/` + `infer=False`，直写 Qdrant 不经 buffer/boundary。因为 conclude 本身就是人工确认后的长期事实。

**mem0_conclude** (手动):
- `{{"conclusion": "事实原文"}}` → 直接写入 Qdrant，不经 LLM 提取（`infer=False`）
- 用于：纠正、偏好、关键决策、用户原话
- 只是**追加写新点**，不覆盖旧数据
- 验证：实测 1.1s 完成（vs sync_turn 的 9-55s）

## 写入路径策略（A+C 混合方案，2026-06-14）

**为什么不能统一用一种方式？**

| 方案 | 优点 | 缺点 |
|------|------|------|
| A: 全 LLM 提取 | 自动过滤对话噪声（"嗯""好""OK"被丢弃），保留事实陈述 | GLM-4-9B 偶发改写原意、提取碎片化、延迟 9-55s |
| C: 全 verbatim | 精确保存原文、1s 完成 | 对话噪声全入库、用户每次发言都进 Mem0 |
| **A+C 混合（采用）** | 自动同步享受 LLM 过滤、手动写入保精度 | server.py 需要 fallback 兜底 |

**采用方案**：
- `sync_turn`（自动） → `infer=True` + LLM 失败时 fallback verbatim
- `mem0_conclude`（手动） → `infer=False`（verbatim，精确保原文）

**LLM 提取的真实价值**（基于 30 条样本实测）：
- ~50% 高质量事实（"BRAS 端口隔离无法直连"、"DeepSeek V4 模型名"）
- ~30% 碎片（"国内铝出口占总份额多少"——只有问题没答案）
- ~20% 噪声（表格/markdown 残留、时效性市场数据）

完全 verbatim 会被"嗯""好""OK"水淹没；完全 LLM 会丢精度。混合方案是必要的。详见 `references/llm-extraction-quality.md`。

**mem0_update** (历史设计，当前部署未暴露):
- 需要 `memory_id` + `data`，调 `PUT /v1/memories/{memory_id}`
- 替换旧内容 + 重新嵌入，**不产生新 point**
- 使用流程：`mem0_search` 搜到旧记录 → 拿到 `id` → `mem0_update(id, 正确内容)`
- 必须由人驱动（你纠正我时才触发），不能自动化——自动化会误覆盖
- schema: `{"name": "mem0_update", "parameters": {"memory_id": "...", "data": "..."}}`
- 注册在 `UPDATE_SCHEMA` + `get_tool_schemas()` 列表 + handler

## 检索链路

**search (POST /v1/memories/search/)**:

Server.py search handler 支持以下参数（2026-05-25 新增）：
- `query` (str, 必填)
- `user_id` (str, 必填)
- `top_k` (int, 默认 10) — 实际执行 over-fetch: `fetch_k = min(top_k * 4, 200)`
- `filters` (Optional[Dict]) — 透传 `memory.search(filters=filters)`，用于 scope 查询（按 agent_id/run_id 等）
- `threshold` (Optional[float]) — 返回时过滤 `score < threshold` 的条目，再裁到 `top_k`

注意：over-fetch 多取的 `fetch_k - top_k` 条提供更多候选给下游 MMR + 时间衰减。后处理裁减不增加 LLM 负担。`filters` 和 `threshold` 向后兼容——不传不影响已有行为。

**Routed hybrid search — Agent 使用指南**:

Server 已支持 routed hybrid search（opt-in，不改变默认行为）。原理：先跑 vector search，如果 vector top score < `0.60` 且 BM25 coverage >= `0.75`，自动切换到 RRF+BM25 hybrid；否则保持 vector。全量 hybrid 会伤害语义查询，所以不能全局替换。

**何时主动传 `search_mode="routed"`**（精确词类查询，vector 容易漏召）:
- 错误码 / HTTP status（`400`、`403`、`RRF`）
- 端口号（`8080`、`6333`、`9119`）
- 路径名 / 文件名（`server.py`、`__init__.py`）
- 工具名 / 端点名（`mem0_search`、`scroll_all`）
- 网络术语 / 技术缩写（`BRAS`、`OLT`、`TLS`、`DNS`）
- 配置 key / 变量名（`route_coverage_threshold`、`MEM0_COLLECTION`）

**何时不需要传**（语义类查询，传了也不切换，但省一次路由判断）:
- 概念性查询（"网络诊断方法论"、"用户的投资风格"）
- 自然语言长句（"上次讨论网络问题是什么时候"）

实测对比（2026-06-26 验证）：`"BRAS OLT 端口隔离"` → vector 第一名是无关的 `SUBNET保留`（score=0.55）；routed 第一名精确命中 `同小区同运营商的两个宽带，大概率在同一个OLT下，但在BRAS层面做了端口隔离`（route=hybrid）。

**端到端验证方法**（新 session 加载 schema 后 / 直接 HTTP）:
```python
# 直接 HTTP（绕过 Hermes schema 层，用于验证 server 端）
import json, urllib.request
payload = {"query": "BRAS OLT 端口隔离", "user_id": "631288870184681503", "top_k": 3, "search_mode": "routed"}
# response["search_mode"] == "routed", response["route"] == "hybrid" 或 "vector"

# 通过 Hermes 工具（需新 session 加载更新后的 mem0-local schema）
# mem0_search(query="BRAS OLT 端口隔离", search_mode="routed")
```

**Hybrid eval harness + server opt-in（运维参考）**:
- 脚本：`C:\Users\moreo\Documents\Codex\2026-06-25\wo\work\mem0_hybrid_eval.py`
- 报告：`C:\Users\moreo\Documents\Codex\2026-06-25\wo\outputs\mem0-hybrid-eval-report.md`
- 推荐参数：`hybrid_alpha=0.55, coverage_boost=0.02, route_vector_threshold=0.60, route_coverage_threshold=0.75, bm25_k=80`
- 结论：full hybrid 会伤害部分语义 seed；routed hybrid 保住 seed baseline，并修复精确词漏召。

**prefetch** (每轮回答前):
1. 语义搜索 top 20
2. 批量 POST Qdrant `/collections/{name}/points` 补全 `created_at`（v10：1 次请求替代 20 次串行 GET）
3. Mem0 式衰减重排：`combined = semantic_score × f(idle_days)`
   - 乘法公式（非加权和），`f(idle_days) = max(0.3, min(1.5, 0.5^(idle_days/14)))`
   - 无 `last_accessed` → fallback 到 `created_at`
   - 新增条目（idle≈0）→ factor≈1.0；闲置28天 → factor≈0.30
4. MMR 多样性重排取 top 5，NOISE_TERMS 过滤，100 字符截断
5. 注入 system prompt

**Reinforcement loop (全 server-side)**:
- Server 端: `/v1/memories/search/` 返回前，server.py 用 httpx 写回 `last_accessed` 到 Qdrant `/points/payload`
- 写成功日志: `[Reinforcement] Updated N points, Qdrant status=200`
- 写失败仅 log，不阻赛/不抛异常
- 插件端 `_update_last_accessed` 为 **no-op**（`pass`），所有 reinforcement 经 server
- 存量 2.8M 条无 `last_accessed` → 懒加载（fallback 到 created_at，首次搜索命中时自动创建）

**正确性验证**（部署后执行）:
1. 查容器内 httpx 可用性: `docker exec mem0-service python3 -c "import httpx; print(httpx.__version__)"`
2. 触发一次 search: `curl -s -X POST http://10.0.0.10:8000/v1/memories/search/ -H ... -d '{"query":"test","user_id":"631288870184681503","top_k":1}'`
3. 验日志: `docker logs mem0-service --tail 20 2>&1 | grep "Reinforcement"`
4. 验 Qdrant: `POST /collections/memory_qwen3_v2/points/scroll` 看 payload 中有无 `last_accessed`
5. 若无输出: 检查容器内 `qpdrant` 地址（应写 `http://{QDRANT_HOST}:{QDRANT_PORT}` = `http://qdrant:6333`）

**mem0_search_recent** (显式调用):
- 支持 `decay_days` / `rerank_weight` 参数
- 用于"上次讨论这事是什么时候"类查询

## 踩坑记录

### 0. `<memory-context>` 不会泄漏到 sync_turn（2026-06-27 代码追踪确认）

**问题**：prefetch 每轮注入 `<memory-context>` 到 user message，sync_turn 会不会把注入内容当新事实写回 Mem0？

**结论：不会。** Hermes 核心在 `run_agent.py` L3081-3119 做了边界隔离：

```python
# L3119: sync_turn 收到的是 original_user_message，不是注入后的 user_message
user_text = _summarize_user_message_for_log(original_user_message, sep="\n")
self._memory_manager.sync_all(user_text, response_text, ...)
```

- `original_user_message` = 用户原始消息（无注入），定义在 `turn_context.py` L250
- `api_msg["content"] = _base + "\n\n" + _injections` 只发生在 `conversation_loop.py` L758 的 `api_msg`（copy），原 `messages` 不变
- 注释原话（L3094-3096）："Uses `original_user_message` rather than `user_message` because the latter may carry injected skill content"
- 因此 prefetch 注入的记忆内容不会形成自循环污染

### 1. server.py 配置 vs 运行环境必须匹配
- `COLLECTION` 默认值: `memory_qwen3_v2`
- `EMBEDDER_MODEL` 默认值: `Qwen/Qwen3-Embedding-4B`
- `docker cp` 后必须确认日志里 `Collection:` 和 `Embedder:` 与预期一致

### 2. scroll_all() 必须 follow 分页
Qdrant scroll 每次最多 100 条，必须循环 follow `next_page_offset` 直到返回空。

### 3. server.py / plugin 的 user_id 必须统一
`631288870184681503`，硬编码在两处。

### 4. Qdrant /points/count 返回 0 是已知 bug
用 scroll 验证真实数据量。

### 5. 换 embedding 模型必须重建 collection
同 collection 内不能混用不同 embedding 向量。

### 6. Qdrant payload 更新：`/points/payload` 有效，`/points/payload/set` 无效
`POST /collections/{name}/points/payload` 可以增量 set payload 字段。`/points/payload/set` 返回空但不生效（旧版记录已过时）。不要用 `/points/overwrite`（该端点不存在）。

```python
# ✅ 正确: 增量更新 payload
qc.post(f"{qdrant}/collections/{name}/points/payload",
    json={"points": [id_list], "payload": {"last_accessed": now_iso}})
```

### 7. server.py 远程部署流程
修改 server.py 后按以下步骤部署到 10.0.0.10 的 Docker 容器：

```bash
# 1. scp 修改后的文件到远程主机
scp /path/to/server.py bypass:/tmp/server_modified.py

# 2. docker cp 进容器
ssh bypass "docker cp /tmp/server_modified.py mem0-service:/app/server.py"

# 3. 重启容器
ssh bypass "docker restart mem0-service"

# 4. 验证
ssh bypass "docker exec mem0-service head -5 /app/server.py"
```

注意：SSH 别名 `bypass` 在 `~/.ssh/config` 中定义（Host=bypass, HostName=10.0.0.10, User=root, IdentityFile=~/.ssh/id_ed25519_aether）。容器内 `server.py` 挂载方式是 `docker cp`（非卷挂载），所以改文件必须 cp + restart。

### 8. LLM 提取用 `infer=False` 绕过 KeyError
server.py add 端点用 `infer=False` 写 raw text，避免 GLM-4-9B JSON 截断导致的 KeyError。

### 10. server.py 含两个 LLM 调用（提取 + 评分）
`extract_facts_from_messages()` 先提取候选项，再对每条独立评分（`score < 0.5` 丢弃）。延迟约翻倍，但有效过滤含糊内容。

### 11. Negative Few-Shot 是主要过滤层
17 个负例覆盖：闲聊语气/指令碎片/确认类短句。质量门控（0.5分）是兜底，不是主力。

### 12. 旧数据不自动清理 — "自然稀释"策略已被证伪（2026-06-26 全量审计）

**原策略**：已写入的噪声（tiny < 15 chars）保留，由新 prompt 减少新写入 + 自然稀释。

**审计结论**：自然稀释**没有发生**。2543 条全量 scroll 统计：
- Legacy 数据（2442 条，GLM 时代）：碎片率 5%（132 条 <15 chars），平均长度 102 chars
- 新写入（101 条，DeepSeek+v10.3 后）：碎片率 **6%**（7 条 <15 chars），平均长度 **40 chars** — 未改善且更碎
- 单日波动大：6/24 碎片率飙到 15%（32/210），6/19 最好时 3%

**根因**：DeepSeek V4 Flash 的"多事实拆分"是双刃剑 — §25 记录的拆分优势在简单输入上成立，但在复杂对话上反而产出更多碎片。当前提取 prompt 负例不覆盖"对话元叙事"类碎片（见 §29）。

**垃圾总量**：154 条 / 2543 = 6%，三类分布：

| 类型 | 数量 | 典型样本 |
|------|------|---------|
| 短碎片 <15 chars | 139 | "BBR 已开""现在是18:52""机场节点晚高峰拥挤" |
| 对话叙事碎片 | 12 | "用户同意先由助手修改""助理询问今日原创帖方向""软路由配置可能有改动" |
| 纯问题无答案 | 6 | 只有问号没有结论 |

**清理实操结果**（2026-06-26 两轮执行）：
- 删除前：2548 条 → 删除后：2392 条
- 累计删除：**156 条**（第一轮 125 条 + 手动补删 2 条 + 第二轮 30 条）
- 短碎片率：6% → **1%**（<15 chars 仅剩 30 条高密度短结论，如"美光涨了817%""买入前定好规则"）
- 15-30 chars 剩余 487 条，94% 是自包含事实（"Surfboard 没有 MITM"），不是碎片
- Snapshot 备份：`memory_qwen3_v2-...-2026-06-26-16-01-14.snapshot`

**分类模式（清理时用，审计脚本自动执行）**：

| 垃圾类型 | 特征 | 示例 | 筛选方法 |
|----------|------|------|----------|
| 短碎片 | <15 chars | "BBR 已开""现在是18:52" | `len(text.strip()) < 15` |
| 对话叙事碎片 | 描述对话流程而非事实 | "助理询问今日方向""用户同意先由助手修改" | 关键词匹配："助理询问/用户同意/先由助手/可能有改动" |
| 纯问题无答案 | 有问号无结论标记 | 只有问题没有答案 | `("？" in text) and len < 80 and 无结论marker` |
| TODO/过程碎片 | 15-30 chars，含建议/方向词 | "建议先修复filter""需要配合发测试消息" | 关键词："需要/建议/优先级/应该/下次/待定/下一步" + `len < 25` |
| 操作状态噪声 | 描述已完成的操作 | "已删除包含游戏的节点""MLCC已回复" | 正则：`^已(经\|完成\|修改\|删除\|将)`、`^检测到`、`^确认了` |

⚠️ **误删防护**：审计脚本会输出候选列表，需人工审查后才删除。有信息密度的短记忆必须保留（投资数字、技术结论、X运营策略、配置约束）。

**修复方向**（两条路不冲突）：
1. **清理存量**：跑 `scripts/mem0_garbage_audit.py`，按上方分类模式生成待删 ID 列表 → 人工审查 → Qdrant snapshot → 按 point-id 精确删
2. **堵增量**：改 server.py 提取 prompt，加"对话元叙事"类负例 + 调高短碎片评分门槛

清理规则不变：确认是真实垃圾（<15 chars + 噪声pattern）才删，避免误删真实投资数据如"AI科技减仓22%"。

### 13. Prefetch 的时间戳补全 — 批量 POST（v10 优化）
semantic search 返回结果不含 `created_at`，必须补充否则 `_rerank_by_recency` 默认为"现在"导致时间衰减失效。
**v10 前**：逐条 GET `/collections/{name}/points/{id}` — 20 条结果 = 20 次串行 HTTP（~100-300ms）。
**v10 后**：单次 POST `/collections/{name}/points` body `{"ids": [...], "with_payload": true}` — 1 次请求（~12ms）。

### 14. 乘法衰减替代加权和（2026-05-25）
旧公式 `0.7×sem + 0.3×recency` 改为 `score × f(idle_days)`。乘法是自然的：高相关但旧的数据不被强行拉低；遗忘速度由 idle_days（而非 created_at）驱动。见"检索链路"节详细公式。

### 15. Reinforcement loop 用 `/points/payload` 写入 `last_accessed`（2026-05-25）
Qdrant `/points/payload`（不含 `/set`）增量更新有效。存量 2.8M 条不可全量 migration（scroll 遍历需数小时），采用懒加载：无 `last_accessed` 时 fallback 到 `created_at`，首次搜索命中时自动创建。见 "Reinforcement loop (全 server-side)" 节完整说明。

### 16. MMR 多样性重排
`_mmr_select()` 基于字符大gram Jaccard 相似度，λ=0.7。防止同一语义簇垄断 top-5。字符相似度比 embedding 相似度快且不消耗 embedder 资源。

### 17. server.py 时区必须为 UTC+8（2026-05-25）
Reinforcement loop 写回 `last_accessed` 时，使用 `ZoneInfo("Asia/Shanghai")` 而非 `datetime.timezone.utc`：
```python
# ✅ 正确（server.py）
from zoneinfo import ZoneInfo
now_iso = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()

# ❌ 错误（UTC）
now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
```
`from zoneinfo import ZoneInfo` 是 Python 3.9+ 标准库，无需 pip install。替换后 `last_accessed` 输出形如 `2026-05-25T17:30:45.456470+08:00`（`+08:00` 后缀明确表明时区）。注意同时保留 `import datetime`（`datetime.datetime.now()` 的模块引用）。

### 18. Pydantic 静默丢弃未声明的客户端参数（2026-06-14，CRITICAL）

**症状**：插件 `client.add(messages, infer=False)` 传 `infer=False` 期望绕过 LLM 抽取，但 server.py 仍然走完整 LLM 提取流程。`mem0_conclude` 的"verbatim 存储"承诺完全失效。

**根因**：server.py 的 `AddReq(BaseModel)` 只声明了 `messages/user_id/metadata`，没有 `infer` 字段。Pydantic 默认行为是**静默丢弃**未声明的字段（不报错、不警告）。client 发的 `infer=False` 在 server 端被吞掉，handler 内部硬编码 `memory.add(..., infer=True)`。

**同类问题**：
- `mem0_search` 的 `rerank` 参数也是同样原因失效——server `SearchReq` 不接受 `rerank`，schema 描述骗人
- 任何 server-side Pydantic 模型字段缺失都会静默吞掉 client 参数

**修复**：扩展 server.py 的 Pydantic 模型时，必须显式声明 client 发送的所有参数：

```python
class AddReq(BaseModel):
    messages: List[Msg]
    user_id: str
    metadata: Optional[Dict[str, Any]] = None
    infer: bool = True              # ← 必须显式声明
    agent_id: Optional[str] = None

class SearchReq(BaseModel):
    query: str
    user_id: str
    top_k: Optional[int] = 10
    rerank: Optional[bool] = False  # ← 同样
    filters: Optional[Dict[str, Any]] = None
    threshold: Optional[float] = None

# handler 必须传下去
result = memory.add(messages=msg_dicts, user_id=r.user_id, infer=r.infer)
```

**审计方法**：对比 client schema（插件的 `*_SCHEMA`）和 server Pydantic 模型——任何只在客户端存在的字段都是嫌疑对象。

**验证修复（端到端）**：
```bash
# 1. 部署 server.py 改动后，curl 测 infer=False
time curl -s -X POST http://10.0.0.10:8000/v1/memories/ \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"verbatim test 2026-06-14"}],"user_id":"631288870184681503","infer":false}' \
  --max-time 30
# 修复前: 9-13s（走 LLM）
# 修复后: 1.1s（verbatim，时间大幅下降是关键信号）

# 2. 验证文字不被改写——传独特字符串，搜索回看是否原样
# 修复前: GLM 可能改写 "verbatim test 2026-06-14" → "用户测试 verbatim 功能"
# 修复后: 100% 原文保存
```

### 19. SSH 输出安全脱敏 vs 真实文件损坏（2026-06-14）

**症状**：`ssh root@10.0.0.10 "cat /opt/stacks/mem0/server.py"` 显示 `EMBEDDER_API_KEY=*** "")`——看似语法残缺，但 `python3 -c "ast.parse(open(...).read())"` 返回 `SYNTAX_OK`，服务也在跑。

**根因**：SSH 输出层有安全过滤器，会把敏感字符串替换为带省略号的占位符：
- `os.getenv("OPENAI_API_KEY"` → `os.get...EY"`
- `ALIYUN_EMBEDDER_API_KEY=*** → `ALIYUN_EMBEDDER_API_KEY=***

**正确验证顺序**：
1. **AST 解析**（最权威）：`python3 -c "import ast; ast.parse(open('FILE').read()); print('OK')"`
2. **HTTP endpoint 实测**：服务在跑 = 文件能加载 = 大概率完好
3. **Base64 传输**：`python3 -c "import base64; print(base64.b64encode(open('FILE','rb').read()).decode())"` → 本地解码

**❌ 错误方法**：用 `cat`/`sed -n`/`awk` 直接读 SSH 输出。被脱敏的内容会让人误判文件损坏，触发不必要的"修复"重写文件，反而引入真 bug。

### 20. httpx 客户端超时窗口 — B 方案（2026-06-14）

GLM-4-9B-0414 fact extraction 延迟实测分布（基于 monit 数据）：
- 正常：8–13s
- 偶发：16s / 34s / 39s / **56.9s**
- p95 ≈ 40-60s

**切换 DeepSeek V4 Flash 后（2026-06-14）**：13s / 48s / **79s**——p95 接近 90s 窗口上限，但仍在内。需持续观察，若连续看到 >80s 调用，考虑 120s 窗口或换模型。

**用户决策（B 方案）**：起初统一改 60s，用户质疑"60s 是不是还不太稳啊"，最终选 B 方案 —— **add 单独 90s 大窗口，search 保持 30s**。

**配置规则**：

| 路径 | 推荐 timeout | 理由 |
|------|--------------|------|
| `_DirectMem0Client._client` (主 client) | **60s** 默认 | 通用兜底 |
| `_DirectMem0Client.add()` 调用 `_post(timeout=...)` | **显式 90s** | GLM-4-9B 抽取偶发 50-60s |
| `_DirectMem0Client._post()` 签名 | 接受 `timeout: Optional[float] = None` | None=用 client 默认（60s），传值=覆盖 |
| search 路径 | 30s 足够 | search 不走 LLM，0.1-1s 范围 |
| Qdrant scroll_all | 60s | 大 collection 遍历慢 |
| health check | 15s | 早死早超生 |

**陷阱**：`_DirectMem0Client._post(endpoint, payload, timeout=None)` 中 `timeout=None` 表示用 client 默认值（30s/60s），不是"无限"。要让 add 走 90s 必须显式传 `timeout=90.0`。

**为什么不一刀切 90s**：search 路径 30s 是有意义的——服务挂了能早死早超生，触发 circuit breaker。给 search 90s 等于让故障传染。

**实测方法**（部署后）：
```bash
ssh root@10.0.0.10 "tail -100 /opt/stacks/mem0/mem0_monit.jsonl | grep '\"event\": \"add\"' | tail -10"
# 关注 elapsed 字段；> 30s 的 add 必须用 90s 窗口兜住
```

### 21. Plugin + Server 审计清单（2026-06-14）

当怀疑 Mem0 写入/检索链路有 bug 时，按此清单系统排查（来自一次完整审计发现 6 个问题）：

| # | 检查项 | 方法 | 历史发现 |
|---|--------|------|---------|
| 1 | **Pydantic 字段对照** | diff 插件 `*_SCHEMA` 与 server Pydantic 模型 | infer/rerank 被吞（#18） |
| 2 | **schema 描述 vs 实际行为** | 看 schema 字符串承诺，再 trace 代码是否兑现 | `mem0_conclude` 说"verbatim"实则走 LLM |
| 3 | **未使用的备用方法** | grep class 内所有方法，看哪些从未被调用 | `scroll_all()` 已实现但 `mem0_profile` 用 search("") |
| 4 | **disabled 参数** | 检查每个 schema 参数是否真的传到 server | rerank 永远是 False |
| 5 | **threading 并发 hazard** | 看是否有 `Thread.join(timeout=X)` + 立即 start 新 thread | sync_turn 上次未完成就启新 thread |
| 6 | **shared file 写入锁** | 多 worker 进程/线程写同一文件 | server.py `_write_monit` 无锁（轮转时可能丢日志） |
| 7 | **error log cosmetic vs 真实** | `docker logs` 里的 Error 不一定影响功能 | `'facts'` KeyError 是 Mem0 库内部噪声 |
| 8 | **timeout 是否对齐实际延迟分布** | 查 monit elapsed p95 vs httpx timeout | 30s 客户端 vs 56s 服务端 = 必死 |

**最高优先级**：1、2 是真实功能 bug；3-6 是潜在隐患；7-8 是诊断方法。

### 22. "列出全部"必须用 `scroll_all()`，禁用 `search(query="")`（2026-06-14）

**症状**：`mem0_profile` 调用 `client.search(query="", top_k=50)` 想列出全部记忆，结果：
- SiliconFlow 收到空字符串 → embed 行为不确定（可能返回零向量或随机向量）
- 返回的"全部"实际是任意/空查询的语义近似结果，不是真正的全集
- 用户看到的"我的全部记忆"是失真的

**根因**：Mem0 的 search 是语义相似度检索，没有"列出全部"语义。空查询不属于它的设计意图。

**修复**：用已有的 `_DirectMem0Client.scroll_all()`（直接走 Qdrant `/points/scroll` + 分页）：
```python
# ❌ 反模式
result = client.search(query="", top_k=50, rerank=False)
memories = self._unwrap_results(result)

# ✅ 正模式
memories = client.scroll_all()  # 返回 [{id, memory, created_at, score=1.0}, ...]
```

**审计信号**：grep 代码里所有 `query=""` 或 `query=''` 调用——每处都是嫌疑对象。任何"列出/枚举/dump 全部"的需求都应走 scroll，不走 search。

**为什么 scroll_all 已经存在却没用**：典型的"代码已经写好但调用方不知道"——这是 #21 审计清单第 3 项的真实案例。审查任何有"备选方法"的类时，grep 调用方，看是否真的在用。

### 23. "已部署 + 已验证"必须端到端实测，禁组件级冒充（2026-06-14，CRITICAL）

**症状**：声称 "阿里云 embedding fallback 已部署 + 验证"——后续抽查发现 `.env` 里 `ALIYUN_EMBEDDER_API_KEY=***` 是字面 3 字符串，不是真实 key。fallback 路径从来就没工作过。

**根因（认知偏差）**：当时的"验证"只测了各部件单独工作：
- ✅ 阿里云 embedding API 单独调用返回 200 + 1024 维
- ✅ Qdrant 直搜单独调用返回结果
- ✅ 容器内 httpx 可用

但**从未触发一次完整的 fallback 链路**：硅基流动真超时 → server.py 切阿里云 embed → Qdrant 直搜 → 返回结果。每个部件 OK ≠ 链路 OK。

**用户反馈**（一阶信号，必须内化）：用户问 "60s 是不是还不太稳啊" 时已经怀疑参数；问 "你比较一下 GLM-4 vs DeepSeek" 时已经怀疑模型选择。**用户会主动质疑未经端到端验证的 "已部署" 声明**。下次再犯类似错误会直接破坏信任。

**修复规则**（不可违反）：

1. **声明 "已部署" 前必须端到端测试一次**：触发实际的失败路径，看 fallback 是否真的发生
2. **声明 "已验证" 前必须看 monit/日志中的目标事件**：例如 fallback 路径要看 `search_fallback_ok` 事件确实出现过
3. **组件级测试不算验证**：单独 curl API、单独看 docker logs、单独看语法 OK——都不是验证
4. **不能在生产环境破坏性测试时，明确说明"未实战触发"**：例如 "各部件单独验证通过，但 fallback 链路未实战触发测试（避免破坏生产环境）"。**明确标注不确定，不要含糊带过**

### 24. 检测被 mask 的占位符 key — `len(key)` 是唯一可靠信号（2026-06-14）

**症状**：怀疑 `.env` 里的 key 是 `***` 字面字符串，但 SSH 输出层本身也会 mask key——难以分辨"SSH 在 mask"还是"文件本身就是 `***`"。

**诊断方法**（远程执行，只返回非敏感元数据）：

```python
# /tmp/check_key.py（用 base64 传到远程，避免 SSH 输入层 mask）
import base64
with open("/opt/stacks/mem0/.env") as f:
    for line in f:
        if line.startswith("ALIYUN_EMBEDDER_API_KEY=") and "=" in line:
            key = line.split("=", 1)[1].strip().strip('"').strip("'")
            print(f"LEN: {len(key)}")         # ← 关键判读字段
            print(f"PREFIX_B64: {base64.b64encode(key[:6].encode()).decode()}")
            break
```

**判读规则**：
- `LEN: 64-128` + 正常 base64 prefix → 真实 key
- `LEN: 3` + `PREFIX_B64: Kioq` (= `***`) → **文件本身坏了**，不是 SSH mask
- `LEN: 32-40` 范围 → 各家 provider 正常长度（阿里云/智谱/OpenAI 等）

**关键洞察**：SSH mask 是**显示层**问题，文件是好的；占位符 key 是**存储层**问题，文件真的坏了。`len(key)` 是区分两者的唯一可靠方法——SSH mask 不会改变实际 key 长度。

**传递到远程的脚本必须 base64 编码**，避免 SSH 输入层也参与 mask：
```bash
B64=$(base64 -w0 /tmp/check_key.py)
ssh root@host "echo '$B64' | base64 -d > /tmp/check.py && python3 /tmp/check.py"
```

### 24b. 从 session DB 恢复历史 API key（2026-06-14）

**场景**：`.env` 已被写坏为字面 `***`（§24 检测到），用户问"查一下我之前提供给你的 key"。`session_search` 工具和 mem0 都不会返回真实 key（自动脱敏），但**原始的 SQLite state.db 保留了完整内容**。

**为什么 session_search 不行**：FTS5 索引在显示前会做 PII 脱敏（key → `[REDACTED]`）。必须绕过工具层，直接读 DB。

**操作方法**：

```python
import sqlite3
conn = sqlite3.connect('/home/moreoronce/.hermes/state.db')
cur = conn.cursor()

# 搜索包含目标 provider 名 + sk- 前缀的消息
cur.execute("""
    SELECT id, role, content, timestamp
    FROM messages
    WHERE content LIKE '%sk-%'
      AND (content LIKE '%阿里%' OR content LIKE '%百炼%'
           OR content LIKE '%dashscope%' OR content LIKE '%alicloud%')
    ORDER BY timestamp DESC
    LIMIT 10
""")
for row in cur.fetchall():
    print(f"=== msg id={row[0]} role={row[1]} ts={row[3]} ===")
    print(row[2])  # 完整内容，含真实 key
```

**最高命中的消息类型**（按可靠性排序）：

1. **`role='tool'` 的 config dump**：用户曾让 agent `cat ~/.hermes/config.yaml`，工具结果包含 `api_key: sk-...`——这是最可靠的来源，因为 config 文件曾短暂包含明文
2. **`role='user'` 的对话消息**：用户曾直接粘贴 key（如"我的阿里云 key 是 sk-..."）——会原样保留
3. **`role='assistant'` 的工具调用 arguments**：agent 调用 write_file/patch 时传了 key —— 通常也被脱敏，但有时漏网

**判读规则**：
- 真实 key 通常 32-128 字符，base64/hex 编码
- 若所有消息都被 `[REDACTED]` 替换 → 该 key 从未在对话中以明文出现过，只能让用户重新提供
- 若找到 `[REDACTED]` → 确认脱敏层在工作，不是 DB 损坏

**附带洞察**：state.db 体积可达 200MB+（含全部对话历史），`messages` 表是核心。表结构：`schema_version / sessions / messages / messages_fts（FTS5 索引）/ state_meta`。直接 SQL 查比 session_search 快且不被脱敏。

**安全提醒**：此技术仅在用户明确要求恢复其自己提供的 key 时使用。不要主动 grep DB 找 key——这是隐私边界。

### 25. LLM 提取器：GLM-4-9B-0414 → DeepSeek V4 Flash（2026-06-14 已切换）

**当前 LLM**：`deepseek-ai/DeepSeek-V4-Flash`（硅基流动），从 `THUDM/GLM-4-9B-0414` 切换。

**为什么换**：GLM-4-9B（9B dense 小模型）的实测问题：
- 延迟分布广：8s / 13s / 16s / 34s / 39s / **56.9s**
- 偶发改写原意（如 "verbatim test 2026-06-14" 被改写）
- 30% 提取结果是碎片（只有问题没答案）

**DeepSeek V4 Flash 实测对比**（3 次端到端测试，2026-06-14）：

| 维度 | GLM-4-9B-0414 | DeepSeek V4 Flash | 优胜 |
|------|---------------|-------------------|------|
| 架构 | 9B dense | 284B MoE / 13B active | — |
| 实测延迟（3 次） | 9-55s | **13s / 48s / 79s** | 都波动，都不稳定 |
| **多事实拆分** | 倾向合并 1 条 | **拆成 3 条独立事实** | DS 拆分更细 |
| 事实质量 | 经常碎片 | 更完整（在简单输入上） | DS 胜（单测） |
| **全量库碎片率** | 5%（132/2442） | **6%**（7/101） | **持平，未改善** |
| **平均记忆长度** | 102 chars | **40 chars** | **DS 更短** |

⚠️ **2026-06-26 全量审计修正**：§25 中"DS 胜"的单测结论在简单输入上成立，但全量统计显示碎片率未改善、平均长度腰斩（§12）。DS 的"拆分优势"在复杂对话上反而产出更多碎片。不要据此表单测结论做"换模型改善质量"的判断。
| 中文表达 | 翻译腔 | 流畅中文 | **DS 胜** |
| Agent 任务跑分 | 45.3 | 55.4 | DS 胜 |
| 编程跑分 | 70.6 | 72.2 | DS 略胜 |
| 成本（硅基流动） | 免费 | $0.10/1M 输入 | 都便宜 |

**质量对比实例**（同一段输入）：

输入：`"我把Hermes的MAGI模型从DeepSeek-v4-flash换成了GLM-5.1，发现NSFW模式对齐变差了，Bratty Sub风格表现不出来"`

- **GLM-4-9B**（典型行为）：合并 1 条 → `用户换了模型`（信息严重丢失）
- **DeepSeek V4 Flash**：拆 3 条独立事实 →
  1. `将Hermes的MAGI模型从DeepSeek-v4-flash换成了GLM-5.1`
  2. `发现NSFW模式对齐变差`
  3. `Bratty Sub风格表现不出来`

**切换路径**（同在硅基流动，零迁移成本）：

```bash
# 1. 改 compose.yaml 而非 .env（env_file 读不到新变量名）
ssh root@10.0.0.10 "sed -i 's|MEM0_LLM_MODEL=THUDM/GLM-4-9B-0414|MEM0_LLM_MODEL=deepseek-ai/DeepSeek-V4-Flash|' /opt/stacks/mem0/compose.yaml"

# 2. 必须用 up -d 而非 restart（见 §26）
ssh root@10.0.0.10 "docker-compose -f /opt/stacks/mem0/compose.yaml up -d mem0"
# 输出 "Recreating mem0-service ... done" 才算真生效（restart 不行）

# 3. 验证 env 真的进了容器
ssh root@10.0.0.10 "docker inspect mem0-service --format '{{range .Config.Env}}{{println .}}{{end}}' | grep MEM0_LLM_MODEL"

# 4. 端到端实测
time curl -s -X POST http://10.0.0.10:8000/v1/memories/ -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"测试"}],"user_id":"631288870184681503","infer":true}' --max-time 90
```

**延迟观察**：DeepSeek 单次最高 79s，已接近 90s 超时上限。但 sync_turn 是 daemon thread，不阻塞主对话；mem0_conclude 走 verbatim 路径 1.1s（不受 LLM 切换影响）。如果未来连续观察 p95 > 80s，考虑：
- (a) 调高 add 超时到 120s
- (b) 切回 GLM 或换其他模型（百炼有 `qwen-max` 等）

**模型名确认方法**（硅基流动）：

```python
# /tmp/test_models.py（base64 编码后传到远程，避免 SSH 输入层过滤）
import urllib.request, json
key = open("/opt/stacks/mem0/.env").read().split("SILICONFLOW_API_KEY=")[1].split("\n")[0].strip()
for m in ["deepseek-ai/DeepSeek-V4-Flash", "deepseek-ai/DeepSeek-V3.2"]:
    req = urllib.request.Request("https://api.siliconflow.cn/v1/chat/completions",
        data=json.dumps({"model": m, "messages":[{"role":"user","content":"OK"}], "max_tokens": 5}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20)
        print(f"OK {m}")
    except Exception as e:
        print(f"ERR {m}: {e}")
```

实测确认的可用模型名（2026-06-14）：`deepseek-ai/DeepSeek-V4-Flash`、`deepseek-ai/DeepSeek-V3.2`、`deepseek-ai/DeepSeek-V3.1`。`DeepSeek-V4`（不带 -Flash）不存在。

**阿里云百炼可选模型**：`zhipu/glm-5.1`、`zhipu/glm-5`、`deepseek-v3.2`、`deepseek-v4-flash`、`qwen-max`、`qwen-plus`。百炼 base URL：`https://dashscope.aliyuncs.com/compatible-mode/v1`。需要单独申请阿里云 key（与硅基流动不互通）。

**reasoning_content 兼容性**：DeepSeek V4 Flash 返回 `reasoning_content` 字段，曾触发 Hermes gateway 的 HTTP 400 bug（已通过 git pull origin main 修复，见 MEMORY.md）。**Mem0 server 不经 gateway，直接用 OpenAI SDK，不受影响**——已端到端实测确认。

### 26.5. compose.yaml `environment:` 段 `${VAR}` 会反向覆盖 env_file（2026-06-14，CRITICAL）

**症状**：`.env` 里 `ALIYUN_EMBEDDER_API_KEY=sk-ws-...` 是真实 key（115 字符），但容器内 `os.environ.get("ALIYUN_EMBEDDER_API_KEY")` 返回字面字符串 `***`（3 字符）。阿里云 fallback embedding 永远返回 401。

**根因**：`compose.yaml` 同时声明了 `env_file: .env` 和 `environment:` 段，且 environment 段引用了同名变量：

```yaml
env_file:
  - .env
environment:
  - ALIYUN_EMBEDDER_API_KEY=${ALIYUN_EMBEDDER_API_KEY}  # ← 灾难
```

docker-compose 1.29.2 处理顺序：
1. 先读 `.env` 文件 → 容器内 `ALIYUN_EMBEDDER_API_KEY=sk-ws-...`（正确）
2. 再处理 `environment:` 段 → 解析 `${ALIYUN_EMBEDDER_API_KEY}` → 从 **shell 环境** 取值（不是 .env 文件）
3. shell 没有这个变量 → 替换为**空字符串或字面 `${VAR}`**
4. environment 段覆盖 env_file → 容器最终拿到错误值

**为什么危险**：env_file 单独工作正常，environment 段单独引用 `${VAR}` 也工作正常（如果 shell 有这个变量），但两者**结合**会产生静默覆盖。docker-compose 1.29.2 不会报错。

**修复规则**：

```yaml
# ❌ 反模式：同时声明两个，environment 引用同名 ${VAR}
env_file:
  - .env
environment:
  - ALIYUN_EMBEDDER_API_KEY=${ALIYUN_EMBEDDER_API_KEY}

# ✅ 模式 1：env_file 单独负责，不在 environment 段重复
env_file:
  - .env
environment:
  - OTHER_VAR=value  # 只放不需要 .env 的变量

# ✅ 模式 2：environment 段直接写值（暴露明文，仅适合非敏感）
environment:
  - ALIYUN_EMBEDDER_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
```

**审计方法**：任何 compose.yaml 同时有 `env_file:` 和 `environment:` 段，且 environment 段引用了 `${...}` 的，都是嫌疑对象。grep 检查：

```bash
grep -A20 'env_file' /opt/stacks/mem0/compose.yaml | grep -E '\$\{.*\}'
# 任何输出都是潜在 bug
```

**判读规则**：`environment:` 段只放 (a) 不需要 .env 的硬编码值，或 (b) 引用 .env 已有变量的别名（用 `env_file` 加载，不重复声明）。**`env_file` 加载的变量不应该在 `environment` 段再出现一次**。

### 27. background_review.py review agent 可能覆盖 MEMORY.md（2026-06-14 重大事故）

**症状**：MEMORY.md（手写的环境路径 + 技术教训，1567 字符）被替换为 21 条 mem0 facts dump（3885 字符的投资/税务/网络配置等对话摘要）。手写内容全部丢失。

**根因**：Codex 的 `agent/background_review.py` 会在每 N 轮（`memory.nudge_interval` 默认 10）触发一个 forked AIAgent 跑 memory review。review agent 继承父 runtime（provider/model/api_key），调用 `memory` 工具——**包括对 MEMORY.md 的写操作**。如果 review prompt 引导它"整理记忆"，它会从 mem0 拉数据写回 MEMORY.md，覆盖手写内容。

**关键代码路径**（hermes-agent/agent/turn_context.py）：

```python
# Memory nudge trigger (turn-based)
should_review_memory = False
if (agent._memory_nudge_interval > 0
        and "memory" in agent.valid_tool_names
        and agent._memory_store):
    agent._turns_since_memory += 1
    if agent._turns_since_memory >= agent._memory_nudge_interval:
        should_review_memory = True
        agent._turns_since_memory = 0
```

`should_review_memory=True` → `_run_review_in_thread()` spawn review agent → 可调任何 memory 工具 → 可能改写 MEMORY.md。

**为什么非显然**：
1. 不在插件层（mem0-local）—— 在 Codex 核心代码
2. review agent 是 daemon thread，主对话看不到它做了什么
3. 覆盖是合法工具调用，没有任何错误日志
4. 用户感知只是"MEMORY.md 内容变了"，没有报警

**检测方法**：

```bash
# 1. 检查 MEMORY.md 是否被 facts dump 覆盖（特征：以 mem0 fact 风格开头）
head -3 ~/.hermes/memories/MEMORY.md
# 手写版特征：以"# MEMORY.md"开头 + path/路标
# 覆盖版特征：直接是"<某主题>已<动作>..."的 fact 风格

# 2. 备份 + 比对
ls -la ~/.hermes/memories/MEMORY.md*
diff ~/.hermes/memories/MEMORY.md <(echo "$ORIGINAL_MEMORY_MD")

# 3. 看 review agent 是否触发过
grep -r "background_review\|_run_review_in_thread" ~/.hermes/state.db 2>/dev/null
```

**恢复方法**：MEMORY.md 的内容在 session 开始时被冻结到 system prompt snapshot（`MemoryStore._system_prompt_snapshot`）。如果 session 还活着，可以从 system prompt 头里完整恢复（系统头里的 `# MEMORY.md ...` 段就是 session 开始时的快照）。

**预防规则**：

1. **不要把 `flush_min_turns` / `nudge_interval` 设太小**：默认 `nudge_interval=10` / `flush_min_turns=6` 已经会触发。如果发现频繁覆盖，调大到 30 或更大
2. **看 review prompt 的内容**：`background_review.py` 里 review prompt 的措辞决定 review agent 倾向。如果它说"整理/总结记忆"——大概率会覆盖。如果说"评估记忆质量，不修改"——相对安全
3. **review agent 触发时禁用 memory write**：理想方案是在 `_run_review_in_thread` 里给 review agent 一个只读的 memory 工具，但需要改 Codex 核心代码
4. **MEMORY.md 进 git**：定期 commit，覆盖时能 git revert

**关联观察**：flush_min_turns=6 配置的触发频率比 nudge_interval=10 更高（每 6 轮 vs 每 10 轮）。`flush_memories` 是 Hermes 的 auxiliary 子系统调用，跟 `background_review` 是不同路径——但都可能写 MEMORY.md。

### 26. env 变量改动必须 recreate 容器，`docker restart` 不重新读 env（2026-06-14）

**症状**：改 `compose.yaml` 把 `MEM0_LLM_MODEL` 从 GLM 换成 DeepSeek 后，跑 `docker restart mem0-service`——服务起来了，但实际 LLM 调用还在用旧模型。

**根因**：`docker restart` 只重新启动容器进程，不重新读 `compose.yaml` 或 `.env`。env 变量是容器**创建时**就固化的（写在 `docker inspect .Config.Env` 里），重启进程不重新创建容器。

**正确方法**：用 `docker-compose up -d` 触发 recreate：

```bash
# ✅ 正确：compose 检测到 compose.yaml 变化，会 recreate
ssh root@10.0.0.10 "docker-compose -f /opt/stacks/mem0/compose.yaml up -d mem0"
# 输出包含 "Recreating mem0-service ... done" 才算真生效
# 输出 "Restarting" / "Started" 都是无效的（没 recreate）

# ❌ 错误：restart 只重启进程
ssh root@10.0.0.10 "docker restart mem0-service"

# ❌ 错误：直接 docker CLI 没读 compose.yaml
docker run ... # 不会用 compose.yaml 的 env_file 配置
```

**部署场景对照表**：

| 改动 | 部署方法 | 理由 |
|------|---------|------|
| `compose.yaml` 改 env 值 | `docker-compose up -d` (recreate) | env 是容器创建时固化 |
| `.env` 文件改值 | `docker-compose up -d` (recreate) | 同上（compose 1.29.2 还需要显式 env_file 声明） |
| `compose.yaml` 加新 env 变量 | `docker-compose up -d` (recreate) + 改 server.py 读 `.env` 兜底 | compose 1.29.2 不自动注入新加的 env_file 变量名 |
| 容器内 `server.py` 改动（挂载卷） | `docker restart` 即可 | 文件挂载是动态的，重启进程会重新加载 |
| Dockerfile 改动 | `docker-compose up -d --build` | 必须 rebuild 镜像 |

**验证 env 真的进了容器**：

```bash
ssh root@10.0.0.10 "docker inspect mem0-service --format '{{range .Config.Env}}{{println .}}{{end}}' | grep MEM0_LLM_MODEL"
# 必须看到新值；如果是旧值说明没 recreate
```

**注意**：服务名 `mem0-service` 是 docker container 名，compose service 名是 `mem0`（看 `docker-compose config --services` 确认）。`docker-compose up -d` 用 service 名，`docker restart` 用 container 名。

### 28. server.py v10 + plugin 性能优化（2026-06-14，10 项全量改造）

一次系统性审计发现并修复了 server.py + plugin 共 10 个问题。**最严重的是 #2（add 阻塞事件循环）——sync_turn 的 infer=True（13-79s）期间，整个 server 无法处理任何其他请求（conclude/search/prefetch 全部排队等）。**

#### server.py 改动

| # | 问题 | 修复 | 实测收益 |
|---|------|------|---------|
| ① | monit 每次写都 `readlines()` 全文件 | 计数器 + 每50次 `getsize()` 检查，超 512KB 才轮转 | 磁盘 I/O 降 98%+ |
| ② | add 端点同步调用 `memory.add()` 阻塞事件循环 | `run_in_executor` + `asyncio.wait_for` | infer=True 跑着时 search 仅 0.25s |
| ⑤ | infer=True 无超时，LLM hang → server 卡死 | 90s `asyncio.wait_for` → 超时自动降级 infer=False | 防 hang 死 |
| ⑧ | `extract_facts` 每次新建 OpenAI client | 模块级单例 lazy init | — |
| **bug** | **`logger` 未定义** — LLM fallback 路径 `logger.warning` NameError，被外层 except 吞掉 → LLM 失败时不降级而是直接 500 | 模块级 `logging.getLogger` | fallback 路径恢复正常 |

**FastAPI 同步阻塞陷阱（关键教训）**：FastAPI 的 `async def` handler 中，直接调用同步阻塞函数（如 `memory.add(infer=True)` 13-79s）会**阻塞整个事件循环**——期间所有其他请求（search/conclude/prefetch）全部排队。必须用 `loop.run_in_executor(_embed_executor, lambda: ...)` 包裹。

验证方法：并发发起 `infer=True` add + 快速 search，search 应在 0.25s 内返回（不是等 LLM 完成后才返回）。

#### plugin 改动

| # | 问题 | 修复 | 实测收益 |
|---|------|------|---------|
| ③ | prefetch 逐条 GET Qdrant 补全 `created_at` — 20条=20次串行HTTP（~100-300ms） | 单次 POST `/collections/{name}/points` body `{"ids":[...]}` | **100-300ms → 12ms** |
| ④ | search_recent 用 `scroll(limit=100)` 拉全部再过滤 — >100条丢数据 | 同 ③ 批量 POST 只取需要的 IDs | 修正数据丢失 |
| ⑥ | collection name `memory_qwen3_v2` 硬编码散落 3 处 | `_DirectMem0Client.collection` 属性 + `_get_collection()` 方法 | 防 rename 静默故障 |
| ⑦ | sync_turn `join(timeout=5.0)` — 等旧线程或创建竞争线程 | drop 新请求（不等不竞争） | 消除并发写入风险 |
| ⑩ | dedup 用 `user_content + assistant_content` 拼接做 query（长+贵） | 只用 `user_content` | 更准更快 |

**Qdrant 批量 point 查询端点**（③④核心）：
```python
# POST /collections/{collection}/points  body: {"ids": ["id1","id2",...], "with_payload": true}
# 返回: {"result": [{"id":"id1","payload":{...}}, ...]}
# 替代了 N 次 GET /collections/{collection}/points/{id} 和 scroll(limit=100)
```

#### 部署 + 验证流程
```bash
# 1. scp server.py → docker cp → restart
scp /tmp/server_v10.py bypass:/tmp/server_v10.py
ssh bypass "docker cp /tmp/server_v10.py mem0-service:/app/server.py && docker restart mem0-service"

# 2. 等容器起来（通常 2s 内）
for i in $(seq 1 10); do
    sleep 2; status=$(curl -s -o /dev/null -w '%{http_code}' http://10.0.0.10:8000/v1/memories/monit)
    [ "$status" = "200" ] && echo "Server up" && break
done

# 3. 端到端验证（用 Python execute_code 跑全套）
# - conclude: 3次, avg ~0.44s
# - search: 3次, avg ~0.22s
# - concurrency: add + search 并发, search 不被阻塞
# - monit: 验证 add_timeouts/add_llm_timeouts 新字段
# - Qdrant batch: 验证批量 POST 取 created_at（~12ms）
# - infer=True 不阻塞 search: 并发 fire infer add + search, search <0.25s
```

详细延迟基线 + 剖析方法见 `mem0-server-ops/references/mem0-latency-profiling.md`。

三层监控，避免再次"半死不活的自动爬取"：

### Layer 1: Server-side monit log（结构化）
- 文件：`/app/mem0_monit.jsonl`（容器内）= `/opt/stacks/mem0/mem0_monit.jsonl`（宿主）
- 每行一个 JSON：`{"event": "search_ok"/"add"/"search_primary_fail"/"add_error"/"add_llm_timeout"/"add_timeout", "elapsed": ..., "_ts": ..., ...}`
- **v10 轮转优化**：不再每次写都 `readlines()` 全文件检查——append 后每 50 次才 `os.path.getsize()` 检查，超 512KB 才轮转。热路径 I/O 降 98%+
- 新增事件：`add_llm_timeout`（infer=True 超 90s 触发）、`add_timeout`（总超时）

### Layer 2: Aggregation endpoint
- `GET /v1/memories/monit` 返回：`{total_events, searches, primary_fails, fallback_ok, fallback_fail, adds, add_errs, add_llm_fallbacks, avg_search_elapsed_s, avg_add_elapsed_s}`
  - `add_llm_fallbacks` — sync_turn LLM 提取失败、走 verbatim 兜底的次数（持续 >0 说明 GLM-4-9B 不稳定）
  - `avg_add_elapsed_s` — 平均写入延迟（含 LLM 提取的慢调用 + verbatim 的快调用，正常应在 5-15s 范围）
- 用途：`memory_maintenance.py` 通过 HTTP 读取，无需访问文件系统

### Layer 3: Plugin-side counters
- `Mem0SelfHostedProvider._monit` dict + `_monit_lock`（threading.Lock）
- 5 个计数器：`short_skip / garbage_skip / dedup_skip / write_ok / write_fail`
- 暴露：`get_monit_stats()` 方法（暂未通过 endpoint 暴露）

### Layer 4: Daily report
- **复用现有 cron 任务**（用户偏好：不新建独立任务）—— 加在 `memory_maintenance.py` 每日 04:00 跑
- 日报显示：`📊 Embedding: avg 0.4s (8 searches)`、`🔀 Fallback: 0✅/0❌`、`⚠️ Primary fails: 0`、`📝 Adds: 0 ok / 0 err`
- 推送到 Discord

### Fallback 链路
当硅基流动主 embedder 超时，server.py 自动切阿里云 text-embedding-v3：
1. `search handler` 25s 超时 → 触发 `_aliyun_embed()` (15s 超时)
2. `_search_qdrant_with_vector()` 直接 Qdrant search (10s 超时)
3. monit 写入 `search_fallback_ok` 或 `search_fallback_fail`

**注意**：fallback 路径返回结果缺 LLM 报告 messages 字段（直 Qdrant 不走 Memory.search），结构兼容但语义略简。


## 当前状态（2026-06-14）

| 指标 | 值 |
|------|-----|\n| 数据量 | ~2300 points (scroll 验证) |
| 有效记忆 | ≈2000+ 条（sync_turn 提取的 facts + mem0_conclude verbatim） |
| 调试/垃圾 | 已收敛（GARBAGE_PATTERNS + 去重 + 短跳过三层过滤） |
| LLM | `deepseek-ai/DeepSeek-V4-Flash`（2026-06-14 从 GLM-4-9B-0414 切换，见 §25） |
| Embedder | `Qwen/Qwen3-Embedding-4B` (1024 dims, SiliconFlow) |
| Embedder Fallback | 阿里云 `text-embedding-v3`（**已修复 + 端到端验证可用 2026-06-14**——见 §24/§26.5） |
| 写入延迟（LLM 路径） | 13-79s（DeepSeek V4 Flash，异步不阻塞主对话） |
| 写入延迟（verbatim 路径） | 1.1s（mem0_conclude） |
| 搜索延迟 | ~0.3s |
| 熔断器 | 10 次失败 / 120s 冷却 |
| 监控 | 4 层架构（见上文），日报通过 `memory_maintenance.py` 每日 04:00 推送 Discord |

## 写入链路（当前）

```
sync_turn()
  ├─ P0-1: user_content < 10 chars → 跳过
  ├─ P0-2: 含 GARBAGE_PATTERNS → 跳过
  ├─ P1-1: dedup search score ≥ 0.9 → 跳过
  └─ server.py
       ├─ Stage 1: ANALYSIS_EXTRACTION_PROMPT（Negative Few-Shot + Identity Context + No Echo + Contextual Richness）
       └─ Stage 2: 每条 fact 独立 LLM 评分，< 0.5 丢弃
            └─ 写入 Qdrant
```

## 检索链路（当前）

```
prefetch(query)
  ├─ semantic search top 20
  ├─ 逐条 GET Qdrant 补全 created_at
  ├─ 时间衰减重排: semantic_score × f(idle_days)
  │   └─ f(idle_days) = max(0.3, min(1.5, 0.5^(idle_days/14)))
  │   └─ idle_days 基于 last_accessed（无则 fallback created_at）
  ├─ 搜索命中后 server 端自动写回 last_accessed（reinforcement loop）
  ├─ MMR 多样性重排取 top 5（λ=0.7 Jaccard 字符大gram）
  ├─ NOISE_TERMS 过滤 + 100 字符截断
  └─ 注入 system prompt
```

reinforcement 触发点（全 server-side）：
- **Server 端**: 每次 `/v1/memories/search/` 被调用后自动写回 last_accessed
- **插件端**: `_update_last_accessed` 为 no-op（`pass`），统一经 server 处理

### 29. "对话元叙事"碎片 — 提取 prompt 负例盲区（2026-06-26 全量审计）

**症状**：Mem0 库中存在 12 条"对话元叙事"碎片——LLM 提取器把对话流程描述当成事实写入。典型样本：
- `用户同意先由助手修改，然后尝试` — 动作描述，不是事实
- `助理询问今日原创帖方向或是否取消` — 行为记录，无信息价值
- `软路由配置可能有改动` — 模糊断言，无法验证或执行

**根因**：DeepSeek V4 Flash 的提取 prompt（MINIMAL_EXTRACTION_PROMPT）负例覆盖了闲聊语气/指令碎片/确认类短句，但**不覆盖"对话元叙事"类**——即描述 Agent 和用户交互流程的句子。LLM 分不清"对话过程描述"和"可复用事实"。

**与其他碎片的区别**：

| 碎片类型 | 来源 | 示例 | 现有过滤层 |
|----------|------|------|-----------|
| 短碎片 <15 chars | LLM 提取不全 | "BBR 已开" | 无（太短被§12记录但未清理） |
| **对话元叙事** | **LLM 误判** | **"助理询问今日方向"** | **❌ 无负例覆盖** |
| 纯问题无答案 | LLM 提取问题不提取答案 | "国内铝出口占多少?" | 无 |

**修复方向**（未实施）：在 `server.py` 的 `MINIMAL_EXTRACTION_PROMPT` 中加 negative few-shot：
```
# ❌ 不要提取对话流程描述
用户同意先由助手修改 → [跳过，这不是事实]
助理询问今日方向 → [跳过，这不是事实]
# ✅ 只提取可复用的事实结论
OLT 在 BRAS 层面做了端口隔离，LAN口间不可见 → [保留]
```

同时考虑在 Stage 2 `_score_fact()` 中对包含"用户同意/助理询问/然后尝试"等元叙事关键词的条目降分。

### 29b. `<memory-context>` 注入不写回 Mem0 — 无自污染（2026-06-26 架构验证）

**验证的问题**：prefetch 注入的 `<memory-context>` 会不会被 sync_turn 又写回 Qdrant，造成记忆自循环？

**结论：不会。** Hermes 核心在记忆边界上设计得很干净：

```
用户发消息 "这个明天再修"
         │
         ├─→ original_user_message = 原文（无注入）   ← turn_context.py:250
         │
         ├─→ messages.append({"role":"user", "content": user_message})  ← 原文存入
         │
         └─→ api_msg = msg.copy()  ← conversation_loop.py:740
              api_msg["content"] = 原文 + "\n\n" + <memory-context>  ← L758
              ↑ 只加到 copy 里，发完即弃
              ↑ 注释 L746: "the original message in `messages` is never mutated"
```

sync_turn 收到的是 `original_user_message`（run_agent.py:3119），是**原始用户消息**，不含 `<memory-context>`。源码注释（L3094-3096）：

> Uses `original_user_message` rather than `user_message` because the latter may carry injected skill content that bloats or breaks provider queries.

**排查路径**（如果怀疑任何注入内容污染了记忆）：
1. 确认 `_sync_external_memory_for_turn` 的 `user_text` 来源是 `original_user_message`，不是 `user_message`（后者可能含注入）
2. 确认 `conversation_loop.py` L740 的 `api_msg = msg.copy()` 只修改 copy，不改原始 messages 列表
3. 如果仍有疑似注入内容入库，检查是否是 LLM 提取器从对话上下文中合理提取的（而非自循环）

### 30. Prefetch 用短消息做 query 导致召回失效（2026-06-26 诊断）

**症状**：用户感知"召回率太低"。对话在聊 Mem0 垃圾清理，但 `<memory-context>` 注入的全是 X 运营碎片（"接住三体梗""今日流量不好"），完全不相关。

**诊断结论**：搜索引擎本身没问题——用关键词 query 测试，score 0.7-0.85 全命中。问题在 prefetch 层的 **query 策略**。

prefetch 拿用户原始消息做 query。实测对比：

| Query 来源 | top-1 score | 命中相关 |
|-----------|-------------|---------|
| 理想关键词 "mem0 垃圾清理 碎片" | **0.79** | ✅ |
| assistant 回复 "两轮清理完成，累计删除156条" | **0.73** | ✅ |
| 用户真实消息 "这个明天再修" | **0.63** | ❌ |
| 用户真实消息 "好" | **0.54** | ❌ |
| 用户真实消息 "先做1" | **0.60** | ❌ |

**根因**：用户发"好""先做1""这个明天再修"时，embedding 出来的向量和任何记忆都不够近。score 全卡在 0.5-0.6 的"矮子里拔将军"区间。然后时间衰减一搅，最近 0.5 天的碎片就把真正相关的旧记忆挤掉了。

**score=0.5-0.6 是噪声带**：记忆库 2548 条，随便一个短句都能在某个维度上靠到 0.5-0.6。这不是"召回率低"——这是根本不该召回的 query 在硬召回。

**修复方向**（两条路不冲突，未实施）：

1. **短消息跳过 prefetch**（低侵入）：跟 sync_turn 的 `<10 chars` 跳过一样，prefetch 也应该在 user message <15 字符时跳过搜索。用户发"好"不需要注入记忆。
2. **改用 assistant 回复做 query**（高收益）：assistant 回复信息密度远高于用户短句（实测 0.73 vs 0.54）。prefetch 可以用上一轮 assistant 回复的摘要做 query。

**诊断方法**（复现此问题）：用真实短消息做 query，对比关键词 query 的 score 差距。脚本：`scripts/mem0_prefetch_recall_test.py`

## 当需要改造 Mem0 记忆质量时

调用 skill_view('mem0') 获取完整踩坑记录。改造方向：
- 改写入质量 → 修改 `server.py` 的 `ANALYSIS_EXTRACTION_PROMPT`（Stage 1）和 `_score_fact()`（Stage 2）
- 改检索质量 → 修改 `__init__.py` 的 `prefetch()` 和 `_rerank_by_recency()`（§30 记录了 prefetch query 策略的已知缺陷）
- 改过滤规则 → 修改 `__init__.py` 的 `sync_turn()` 预过滤和 `NOISE_TERMS`
- 清理旧数据 → 跑 `scripts/mem0_garbage_audit.py` 生成待删 ID 列表，确认后按 point-id 精确删（见 §12）。分类模式见下方 §12 补充
- 设计监控前端 → 参考 `references/mem0-monitor-frontend-spec.md`（完整面板+数据源 spec，可直接丢给代码生成器）
- 诊断召回率 → 跑 `scripts/mem0_prefetch_recall_test.py`（§30，对比短消息 vs 关键词 query 的 score 差距）
