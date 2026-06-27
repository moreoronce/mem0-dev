# Mem0 Development Directory

这个目录整理了当前机器上 Hermes/Codex 共享 Mem0 的开发文件和生产环境快照。目标是让后续改 Mem0 时能先在一个目录里看清楚三层东西：

- Hermes 本地插件和技能说明
- Codex 侧 MCP server 和 skill 说明
- 生产环境的 `server.py`、Docker compose、OpenAPI/Qdrant 状态快照

## 目录结构

```text
mem0-dev/
  local/
    hermes-plugin/mem0-local/        # Hermes in-process memory provider
    hermes-skills/                   # Hermes mem0 运维/架构技能文档
    codex-mcp/mem0-shared/           # Codex MCP server
    codex-skill/mem0-shared-memory/  # Codex shared-memory skill
  config/
    codex-config.mem0_shared.toml    # Codex MCP 配置片段
    hermes-config.mem0.snippet.yaml  # Hermes 配置中 mem0 相关片段
    mem0-config.json                 # WSL ~/.mem0/config.json
  production/
    server.py                        # 生产容器 /opt/stacks/mem0/server.py 快照
    compose.yaml                     # 生产 /opt/stacks/mem0/compose.yaml 快照
    .env.redacted                    # 生产 .env 脱敏快照
    openapi.json                     # 当前 Mem0 API OpenAPI 快照
    qdrant-collection.memory_qwen3_v2.json
    status.txt                       # 生产容器和文件状态
  scripts/
    sync-from-live.sh                # 从当前本机/生产环境重新同步快照
```

## 当前生产目标

- Mem0 API: `http://10.0.0.10:8000`
- Qdrant: `http://10.0.0.10:6333`
- Collection: `memory_qwen3_v2`
- Shared user id: `631288870184681503`
- Hermes write agent id: `hermes`
- Codex write agent id: `codex`

## 开发入口

- 改 Hermes 插件逻辑：从 `local/hermes-plugin/mem0-local/__init__.py` 开始。
- 改 Codex MCP 工具：从 `local/codex-mcp/mem0-shared/server.mjs` 开始。
- 改生产 API 行为：以 `production/server.py` 为当前生产快照，先做 patch，再按 `local/hermes-skills/mem0-server-ops/SKILL.md` 的部署流程推到容器。
- 查 API 契约：看 `production/openapi.json`。
- 查 Qdrant collection 维度和 payload schema：看 `production/qdrant-collection.memory_qwen3_v2.json`。

## 安全边界

- `production/.env.redacted` 已脱敏，不包含真实 API key。
- 没有复制 `mem0_monit.jsonl` 或 journal 原文，避免把用户内容和运行日志混入开发目录。
- 不要用 Qdrant 用户级批量删除；当前策略是先 snapshot，再按 point id 精确删除。
- 改 `compose.yaml` 或 `.env` 后，生产上需要 `docker-compose up -d` 触发 recreate；单纯 `docker restart` 不会重新读取环境变量。

## 刷新快照

在 WSL Debian 里执行：

```bash
bash /mnt/e/Github/mem0-dev/scripts/sync-from-live.sh
```

刷新脚本依赖 WSL 里的 SSH alias `bypass`，它指向生产机 `10.0.0.10`。
