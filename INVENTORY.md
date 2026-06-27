# Inventory

生成时间：2026-06-27 Asia/Shanghai

## Local Hermes

| File | Source | Purpose |
| --- | --- | --- |
| `local/hermes-plugin/mem0-local/__init__.py` | `/home/moreoronce/.hermes/plugins/mem0-local/__init__.py` | Hermes MemoryProvider 插件，直接调用 self-hosted Mem0/Qdrant |
| `local/hermes-plugin/mem0-local/plugin.yaml` | `/home/moreoronce/.hermes/plugins/mem0-local/plugin.yaml` | Hermes 插件 manifest |
| `local/hermes-skills/mem0/SKILL.md` | `/home/moreoronce/.hermes/skills/mem0/mem0/SKILL.md` | Mem0 umbrella 文档，包含架构、API 契约、踩坑记录 |
| `local/hermes-skills/mem0-server-ops/SKILL.md` | `/home/moreoronce/.hermes/skills/mem0/mem0-server-ops/SKILL.md` | 生产 server.py 运维和部署说明 |

## Local Codex

| File | Source | Purpose |
| --- | --- | --- |
| `local/codex-mcp/mem0-shared/server.mjs` | `C:\Users\moreo\.codex\mcp\mem0-shared\server.mjs` | Codex MCP server，暴露 `mem0_search`、`mem0_search_recent`、`mem0_profile`、`mem0_conclude`、`mem0_health` |
| `local/codex-skill/mem0-shared-memory/SKILL.md` | `C:\Users\moreo\.codex\skills\mem0-shared-memory\SKILL.md` | Codex 共享记忆使用规则 |
| `local/codex-skill/mem0-shared-memory/agents/openai.yaml` | `C:\Users\moreo\.codex\skills\mem0-shared-memory\agents\openai.yaml` | skill 附带 agent 配置 |

## Config

| File | Source | Notes |
| --- | --- | --- |
| `config/codex-config.mem0_shared.toml` | `C:\Users\moreo\.codex\config.toml` | 只截取 `[mcp_servers.mem0_shared]` 段 |
| `config/hermes-config.mem0.snippet.yaml` | `/home/moreoronce/.hermes/config.yaml` | 只截取 mem0 相关上下文，敏感字段脱敏 |
| `config/mem0-config.json` | `/home/moreoronce/.mem0/config.json` | WSL mem0 本地配置 |

## Production

| File | Source | Notes |
| --- | --- | --- |
| `production/server.py` | `bypass:/opt/stacks/mem0/server.py` | 当前生产 Mem0 API server 快照 |
| `production/compose.yaml` | `bypass:/opt/stacks/mem0/compose.yaml` | 当前生产 Docker compose 快照 |
| `production/.env.redacted` | `bypass:/opt/stacks/mem0/.env` | 生产 env 脱敏快照 |
| `production/openapi.json` | `http://10.0.0.10:8000/openapi.json` | 当前 API 契约快照 |
| `production/qdrant-collection.memory_qwen3_v2.json` | `http://10.0.0.10:6333/collections/memory_qwen3_v2` | Collection 状态、维度、payload schema |
| `production/status.txt` | `bypass` SSH + Docker | 生产容器状态和关键文件 stat |

## What Was Intentionally Not Copied

- `/opt/stacks/mem0/.env` 原文：只保留脱敏版。
- `/opt/stacks/mem0/mem0_monit.jsonl`：可能含运行细节和用户内容，只记录文件状态。
- `/opt/stacks/mem0/journal/*.jsonl`：raw turn 证据，不放进开发目录。
- Qdrant snapshots：通常很大，只在生产端按需创建/恢复。
