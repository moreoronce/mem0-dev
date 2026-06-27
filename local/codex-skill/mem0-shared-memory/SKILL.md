---
name: mem0-shared-memory
description: Use shared Hermes/Codex Mem0 memory safely. Use when a task may depend on prior context, durable user preferences, previous local setup, Hermes, WSL, mem0, cross-agent coordination, "上次/之前/继续/你记得", or reusable conclusions that should be searched or stored across Codex and Hermes.
---

# Mem0 Shared Memory

Use the `mem0_shared` MCP tools as a shared long-term memory layer between Codex and Hermes. Treat Mem0 as a source of useful prior evidence, not as guaranteed-current truth.

## Read Workflow

1. Use `mem0_search` first for task-specific prior context.
   - Query with concrete nouns: repo names, tools, paths, error strings, device names, or decisions.
   - Keep `top_k` small at first, usually 5-10.
2. Use `mem0_search_recent` when recency matters.
   - Prefer it for "上次", "最近", "继续", "之前做到哪", or drift-prone setup questions.
3. Use `mem0_profile` sparingly.
   - Use it only for broad preference hydration or when no targeted query is obvious.
4. Verify live state when it is cheap, risky, or likely to have drifted.
   - Local config, running services, ports, package versions, auth state, and generated files should be checked directly before acting.

## Write Policy

Use `mem0_conclude` only for durable, reusable facts:

- Explicit user preferences or corrections.
- Stable local paths, tool wiring, IDs, and configuration decisions.
- Troubleshooting conclusions that should help future Codex/Hermes sessions.
- Cross-agent coordination notes that explain how Codex and Hermes should share context.

Do not write:

- One-off command output, stack traces, transient health checks, or smoke tests.
- Speculation, unverified guesses, or temporary work-in-progress.
- Secrets, tokens, full credentials, private keys, or sensitive raw payloads.
- Noisy summaries of every turn.
- Facts that belong only in Codex's built-in project memory unless the user asked to share them with Hermes too.

## Write Format

Write concise, standalone facts. Include enough context that Hermes or Codex can use the memory later without this chat.

Good:

```text
Codex shared Mem0 MCP uses agent_id=codex while Hermes mem0-local defaults to agent_id=hermes; both share user_id 631288870184681503 and collection memory_qwen3_v2.
```

Bad:

```text
We talked about memory and it worked.
```

## Shared Configuration

Current shared defaults:

- Mem0 server: `http://10.0.0.10:8000`
- Qdrant: `http://10.0.0.10:6333`
- Collection: `memory_qwen3_v2`
- Shared user id: `631288870184681503`
- Codex write agent id: `codex`
- Hermes default write agent id: `hermes`

## Current Server Contract

- Search endpoint is `POST /v1/memories/search/` with the trailing slash.
- Search supports `agent_id`, `run_id`, `fetch_k`, `filters`, `threshold`, and `rerank`.
- Search also supports opt-in routed hybrid via `search_mode="routed"`. Default remains vector search.
- New writes carry payload metadata for `agent_id`, `actor_id`, `source`, `writer`, `status`, `verified_at`, `memory_type`, and `drift`.
- Legacy shared-user points were backfilled on 2026-06-26 by setting payload only; vectors and memory text were not changed. Backfilled points use `source=legacy`, `agent_id=legacy`, `status=active`, and `memory_type=legacy_fact`.
- User-level bulk delete returns 403. Cleanup should use snapshot first, then exact point-id deletion only after explicit user confirmation.

## Hybrid Search Evaluation

- Current production search remains vector-first by default.
- The local read-only harness is `work/mem0_hybrid_eval.py` in `C:\Users\moreo\Documents\Codex\2026-06-25\wo`.
- Do not globally replace vector search with hybrid search. The first eval showed full hybrid improves exact-token canaries but can hurt semantic seed queries.
- Routed hybrid is deployed as an opt-in server mode: pass `search_mode="routed"` to let the server use vector by default, then switch to RRF+BM25 only when vector top score is below `0.60` and the best BM25 candidate covers at least `0.75` of unique query tokens.
- The 2026-06-26 routed baseline used `alpha=0.55` and `coverage_boost=0.02`; it preserved the 12-case seed baseline and improved the 8-case canary baseline.

## Safety

- Prefer explicit user intent before writing shared memories.
- If a test write is unavoidable, delete it immediately and report that it was removed.
- Do not expose or use destructive memory operations by default.
- If memory and live evidence conflict, live evidence wins; mention the conflict briefly.
