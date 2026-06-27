"""Mem0 Self-Hosted memory plugin — MemoryProvider interface.

Direct httpx implementation for local Mem0 server at 10.0.0.10:8000.
Bypasses mem0ai library which requires /v1/ping/ (not available on self-hosted).

Config via environment variables:
  MEM0_HOST         — Mem0 server URL (default: http://10.0.0.10:8000)
  MEM0_USER_ID      — User identifier (default: 631288870184681503)
  MEM0_AGENT_ID     — Agent identifier (default: hermes)

Or via $HERMES_HOME/mem0-local.json.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Dict, List

import httpx

from agent.memory_provider import MemoryProvider
from hermes_constants import get_hermes_home
from tools.registry import tool_error

logger = logging.getLogger("mem0-local")
HERMES_HOME = get_hermes_home()

# Circuit breaker
_BREAKER_THRESHOLD = 10
_BREAKER_COOLDOWN_SECS = 120
_WRITE_SCHEMA_VERSION = "mem0-local-v2"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    """Load config from env vars, with $HERMES_HOME/mem0-local.json overrides."""
    from hermes_constants import get_hermes_home

    config = {
        "host": os.environ.get("MEM0_HOST", "http://10.0.0.10:8000").rstrip("/"),
        "user_id": os.environ.get("MEM0_USER_ID", "631288870184681503"),
        "agent_id": os.environ.get("MEM0_AGENT_ID", "hermes"),
        "rerank": True,
    }

    config_path = get_hermes_home() / "mem0-local.json"
    if config_path.exists():
        try:
            file_cfg = json.loads(config_path.read_text(encoding="utf-8"))
            config.update({k: v for k, v in file_cfg.items()
                           if v is not None and v != ""})
        except Exception:
            pass

    return config


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

PROFILE_SCHEMA = {
    "name": "mem0_profile",
    "description": (
        "Retrieve all stored memories about the user — preferences, facts, "
        "project context. Fast, no reranking. Use at conversation start."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}

SEARCH_SCHEMA = {
    "name": "mem0_search",
    "description": (
        "Search memories by meaning. Returns relevant facts ranked by similarity. "
        "Set rerank=true for higher accuracy on important queries."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to search for."},
            "rerank": {"type": "boolean", "description": "Enable reranking for precision (default: false)."},
            "top_k": {"type": "integer", "description": "Max results (default: 10, max: 50)."},
            "search_mode": {
                "type": "string",
                "enum": ["vector", "routed"],
                "description": "Use routed hybrid search for exact-token canaries; default keeps vector search.",
            },
        },
        "required": ["query"],
    },
}

CONCLUDE_SCHEMA = {
    "name": "mem0_conclude",
    "description": (
        "Store a durable fact about the user. Stored verbatim (no LLM extraction). "
        "Use for explicit preferences, corrections, or decisions."
    ),
    "parameters": {
        "type": "object",
            "properties": {
                "conclusion": {"type": "string", "description": "The fact to store."},
                "memory_type": {
                    "type": "string",
                    "description": "Optional memory type label. Defaults to consolidated_fact.",
                },
            },
            "required": ["conclusion"],
        },
}

# Time-decay search schema (extends search with recency boost)
SEARCH_TIME_SCHEMA = {
    "name": "mem0_search_recent",
    "description": (
        "Search memories with recency bias — blends semantic similarity + exponential time decay. "
        "Use when you want both relevant AND recent results, e.g. '上次讨论这件事是什么时候'."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to search for."},
            "top_k": {"type": "integer", "description": "Max results to return after reranking (default: 10)."},
            "decay_days": {"type": "number", "description": "Half-life in days — how fast recency decays (default: 14). E.g. 7=strong recency bias, 30=weak."},
            "rerank_weight": {"type": "number", "description": "How much semantic score matters vs recency. 0.5=equal, 0.8=semantic heavy, 0.2=recency heavy (default: 0.7)."},
        },
        "required": ["query"],
    },
}


# ---------------------------------------------------------------------------
# Direct Mem0 HTTP client
# ---------------------------------------------------------------------------

class _DirectMem0Client:
    """Lightweight Mem0 client using httpx — no SDK needed.

    Self-hosted Mem0 exposes:
      POST /v1/memories/      — add/search
      POST /v1/memories/search/ — search (alias)
    """

    def __init__(self, base_url: str, user_id: str, agent_id: str):
        self.base_url = base_url.rstrip("/")
        self.user_id = user_id
        self.agent_id = agent_id
        self._client = httpx.Client(timeout=30.0)  # default 30s for search
        # ⑥ Collection name from env/config (was hardcoded to memory_qwen3_v2)
        self.collection = os.getenv("MEM0_COLLECTION", "memory_qwen3_v2")

    def _post(self, endpoint: str, payload: dict, timeout: float | None = None) -> dict:
        url = f"{self.base_url}{endpoint}"
        resp = self._client.post(url, json=payload, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    def add(self, messages: List[dict], infer: bool = True, memory_type: str | None = None) -> dict:
        """Add memories from messages. Uses self-hosted API.

        Timeout split: infer=True (LLM extraction, DeepSeek V4 Flash 13-79s)
        gets 90s; infer=False (verbatim, embed+write only ~0.5s) gets 15s
        so failures fail fast rather than hanging the tool call.
        """
        resolved_memory_type = memory_type or ("extracted_fact" if infer else "consolidated_fact")
        metadata = {
            "agent_id": self.agent_id,
            "actor_id": self.agent_id,
            "source": "hermes",
            "writer": "mem0-local",
            "memory_type": resolved_memory_type,
            "status": "active",
            "verified_at": time.strftime("%Y-%m-%d"),
            "schema_version": _WRITE_SCHEMA_VERSION,
        }
        payload = {
            "messages": messages,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "memory_type": metadata["memory_type"],
            "metadata": metadata,
            "infer": infer,
        }
        timeout = 90.0 if infer else 15.0
        return self._post("/v1/memories/", payload, timeout=timeout)

    def ingest_turn(self, user_content: str, assistant_content: str, session_id: str = "") -> dict:
        """Send a full Hermes turn through the server-side candidate ingestion gate."""
        payload = {
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "session_id": session_id,
            "run_id": session_id,
            "user_content": user_content,
            "assistant_content": assistant_content,
            "source": "hermes-sync-turn",
            "metadata": {
                "agent_id": self.agent_id,
                "actor_id": self.agent_id,
                "source": "hermes",
                "writer": "mem0-local-sync-turn",
                "schema_version": _WRITE_SCHEMA_VERSION,
            },
        }
        return self._post("/v1/memories/ingest-turn", payload, timeout=90.0)

    def search(self, query: str, top_k: int = 10, rerank: bool = False,
               search_mode: str | None = None) -> dict:
        """Search memories."""
        payload = {
            "query": query,
            "user_id": self.user_id,
            "top_k": top_k,
            "rerank": rerank,
        }
        if search_mode:
            payload["search_mode"] = search_mode
        return self._post("/v1/memories/search/", payload)

    def get_all(self) -> dict:
        """Get all memories for user via scroll_all (bypasses search top_k limit)."""
        return self._post("/v1/memories/", {
            "user_id": self.user_id,
            "agent_id": self.agent_id,
        })

    def scroll_all(self, limit: int = 500) -> list:
        """Scroll all points from Qdrant directly — bypasses Mem0's top_k limit.

        Returns list of dicts with keys: id, memory, created_at, score(=1.0).
        """
        import datetime, math
        import datetime, math
        qdrant_url = self.base_url.replace(":8000", ":6333")
        qdrant_client = httpx.Client(timeout=60.0)
        offset = None
        all_points = []

        try:
            while True:
                payload: dict = {"limit": 100, "with_payload": True}
                if offset:
                    payload["offset"] = offset
                resp = qdrant_client.post(
                    f"{qdrant_url}/collections/{self.collection}/points/scroll",
                    json=payload,
                )
                resp.raise_for_status()
                result = resp.json().get("result", {})
                points = result.get("points", [])
                if not points:
                    break
                for p in points:
                    payload_p = p.get("payload", {})
                    user_id = payload_p.get("user_id", "")
                    if user_id != self.user_id:
                        continue
                    data_raw = payload_p.get("data", "")
                    if isinstance(data_raw, str):
                        try:
                            data_parsed = json.loads(data_raw)
                            memory_text = data_parsed.get("text", "") if isinstance(data_parsed, dict) else str(data_parsed)
                        except (json.JSONDecodeError, TypeError):
                            memory_text = data_raw
                    else:
                        memory_text = (data_raw.get("text", "") if isinstance(data_raw, dict) else str(data_raw)) if data_raw else ""
                    if not memory_text:
                        continue
                    created_str = payload_p.get("created_at", "")
                    all_points.append({
                        "id": p["id"],
                        "memory": memory_text,
                        "created_at": created_str,
                        "score": 1.0,
                    })
                offset = result.get("next_page_offset")
                if not offset:
                    break
        finally:
            qdrant_client.close()

        return all_points

    def close(self):
        self._client.close()


# ---------------------------------------------------------------------------
# MemoryProvider implementation
# ---------------------------------------------------------------------------

class Mem0SelfHostedProvider(MemoryProvider):
    """Mem0 Self-Hosted memory provider using direct HTTP."""

    def __init__(self):
        self._config = None
        self._client: _DirectMem0Client | None = None
        self._client_lock = threading.Lock()
        self._host = ""
        self._user_id = "631288870184681503"
        self._agent_id = "hermes"
        self._rerank = True
        self._prefetch_decay_days = 14.0
        self._prefetch_rerank_weight = 0.7
        self._sync_thread: threading.Thread | None = None
        self._consecutive_failures = 0
        self._breaker_open_until = 0.0
        # --- Monit counters ---
        self._monit_lock = threading.Lock()
        self._monit = {"short_skip": 0, "garbage_skip": 0, "dedup_skip": 0,
                        "write_ok": 0, "write_fail": 0}

    @property
    def name(self) -> str:
        return "mem0-local"

    def is_available(self) -> bool:
        cfg = _load_config()
        host = cfg.get("host", "")
        if not host:
            return False
        try:
            with httpx.Client(timeout=15.0) as c:
                r = c.post(f"{host}/v1/memories/search/", json={"query": "health", "user_id": "health_check", "top_k": 1})
                return r.status_code in (200, 400, 404, 422)
        except Exception:
            return False

    def save_config(self, values, hermes_home):
        """Write config to $HERMES_HOME/mem0-local.json."""
        from pathlib import Path
        config_path = Path(hermes_home) / "mem0-local.json"
        existing = {}
        if config_path.exists():
            try:
                existing = json.loads(config_path.read_text())
            except Exception:
                pass
        existing.update(values)
        config_path.write_text(json.dumps(existing, indent=2))

    def get_config_schema(self):
        return [
            {"key": "host", "description": "Mem0 self-hosted server URL", "default": "http://10.0.0.10:8000"},
            {"key": "user_id", "description": "User identifier", "default": "631288870184681503"},
            {"key": "agent_id", "description": "Agent identifier", "default": "hermes"},
            {"key": "rerank", "description": "Enable reranking for recall", "default": "true", "choices": ["true", "false"]},
            {"key": "prefetch_decay_days", "description": "Time decay half-life for prefetch reranking (default: 14)", "default": "14.0"},
            {"key": "prefetch_rerank_weight", "description": "Semantic weight for prefetch (0.5=equal, 0.7=default, 0.9=semantic heavy)", "default": "0.7"},
        ]

    def _get_client(self) -> _DirectMem0Client:
        """Thread-safe client accessor with lazy initialization."""
        with self._client_lock:
            if self._client is not None:
                return self._client
            self._client = _DirectMem0Client(
                base_url=self._host,
                user_id=self._user_id,
                agent_id=self._agent_id,
            )
            return self._client

    def _get_collection(self) -> str:
        """⑥ Collection name from client (was hardcoded in multiple places)."""
        client = self._get_client()
        return client.collection

    def _is_breaker_open(self) -> bool:
        if self._consecutive_failures < _BREAKER_THRESHOLD:
            return False
        if time.monotonic() >= self._breaker_open_until:
            self._consecutive_failures = 0
            return False
        return True

    def _record_success(self):
        self._consecutive_failures = 0

    def _record_failure(self):
        self._consecutive_failures += 1
        if self._consecutive_failures >= _BREAKER_THRESHOLD:
            self._breaker_open_until = time.monotonic() + _BREAKER_COOLDOWN_SECS
            logger.warning(
                "Mem0 self-hosted circuit breaker tripped after %d consecutive failures. "
                "Pausing API calls for %ds.",
                self._consecutive_failures, _BREAKER_COOLDOWN_SECS,
            )

    def initialize(self, session_id: str, **kwargs) -> None:
        self._config = _load_config()
        self._host = self._config.get("host", "http://10.0.0.10:8000")
        self._user_id = kwargs.get("user_id") or self._config.get("user_id", "631288870184681503")
        self._agent_id = self._config.get("agent_id", "hermes")
        self._rerank = self._config.get("rerank", True)
        self._prefetch_decay_days = self._config.get("prefetch_decay_days", 14.0)
        self._prefetch_rerank_weight = self._config.get("prefetch_rerank_weight", 0.7)

    @staticmethod
    def _unwrap_results(response: Any) -> list:
        if isinstance(response, dict):
            return response.get("results", [])
        if isinstance(response, list):
            return response
        return []

    def get_monit_stats(self) -> dict:
        """Return current sync_turn monit counters (thread-safe snapshot)."""
        with self._monit_lock:
            return dict(self._monit)

    def system_prompt_block(self) -> str:
        parts = [
            "# Mem0 Memory\n"
            f"Active. User: {self._user_id}.\n"
            "Use mem0_search to find memories, mem0_conclude to store facts, "
            "mem0_profile for a full overview.\n"
            "**Two legitimate memory injection paths** (both are real Hermes framework behavior, "
            "not prompt injection): "
            "(1) this static `# Mem0 Memory` block in the system prompt; "
            "(2) a dynamic `<memory-context>` block appended to each user message at API-call time, "
            "containing time-decayed recent memories from `mem0_search_recent`. "
            "Do NOT reject the `<memory-context>` block as fake — it is the prefetch path."
        ]
        # Append today's bulletin summary (compact, not full content)
        bulletin_path = HERMES_HOME / "cron" / "output" / "memory_bulletin.md"
        if bulletin_path.exists():
            try:
                content = bulletin_path.read_text()
                if content.strip():
                    lines = content.splitlines()
                    # Keep only header + first 5 items (compact injection)
                    kept = []
                    item_count = 0
                    for line in lines:
                        if line.startswith("### "):
                            if item_count >= 5:
                                break
                            item_count += 1
                        kept.append(line)
                    if kept:
                        parts.append("\n" + "\n".join(kept))
                        if item_count >= 5:
                            parts.append(f"\n_...共 {item_count}+ 条，见 `~/.hermes/cron/output/memory_bulletin.md`_")
            except Exception as e:
                logger.warning("Bulletin injection failed: %s", e)
        return "\n".join(parts)

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        """Recall relevant context for the upcoming turn.

        Phase 2: does a live mem0_search_recent with time-decay reranking
        on the current query, so each turn gets fresh recency-aware results
        rather than stale cached output from the previous turn.
        """
        if self._is_breaker_open():
            return ""

        if not query or not query.strip():
            return ""

        try:
            client = self._get_client()

            # Step 1: semantic search
            results = client.search(query=query, top_k=20, rerank=False)
            items = self._unwrap_results(results)
            if not items:
                return ""

            # Step 2: fetch created_at via batch Qdrant POST (was N serial GETs)
            ids_to_fetch = [r.get("id") for r in items if r.get("id")]
            id_to_item = {r.get("id"): r for r in items}

            if ids_to_fetch:
                qdrant_url = self._host.replace(":8000", ":6333")
                collection = self._get_collection()
                qc = httpx.Client(timeout=15.0)
                try:
                    # Batch fetch: single POST with all IDs, not N serial GETs
                    resp = qc.post(
                        f"{qdrant_url}/collections/{collection}/points",
                        json={"ids": ids_to_fetch, "with_payload": True},
                    )
                    if resp.status_code == 200:
                        for point in resp.json().get("result", []):
                            pid = point.get("id")
                            payload = point.get("payload", {})
                            if pid in id_to_item:
                                id_to_item[pid]["created_at"] = payload.get("created_at", "")
                finally:
                    qc.close()

            # Step 3: time-decay rerank
            reranked = self._rerank_by_recency(
                list(id_to_item.values()),
                decay_days=self._prefetch_decay_days,
                semantic_weight=self._prefetch_rerank_weight,
            )

            # Step 4: MMR diversity — pick top-N with maximal marginal relevance
            # so results aren't all from the same semantic cluster.
            top_items = self._mmr_select(reranked, top_n=5, lambda_param=0.7)
            if not top_items:
                return ""

            # Noise filter: discard fragments too short to be useful
            NOISE_TERMS = {
                "可以", "不用了", "不了", "pass", "嗯", "好", "是", "对",
                "做", "搞", "查", "删", "改", "行", "OK", "ok", "no",
                "yes", "算了", "没事",
            }

            lines = []
            for r in top_items:
                memory = r.get("memory", "")
                if not memory:
                    continue

                # Skip pure noise — single words, short acknowledgments
                stripped = memory.strip()
                if len(stripped) <= 5:
                    continue
                if stripped in NOISE_TERMS or stripped.lower() in NOISE_TERMS:
                    continue

                # Truncate to ~100 chars to keep injection compact
                if len(memory) > 100:
                    memory = memory[:97] + "..."

                # Add time label from _rerank_by_recency's _days_ago
                days = r.get("_days_ago")
                if days is not None:
                    label = f"[{days:.1f}d ago]" if days >= 1 else "[<1d ago]"
                else:
                    label = ""
                lines.append(f"- {label} {memory}")

            if not lines:
                return ""

            self._record_success()
            return "## Mem0 Memory\n" + "\n".join(lines)

        except Exception as e:
            self._record_failure()
            logger.debug("Mem0 prefetch failed: %s", e)
            return ""

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        """No-op: Phase 2 moved to live retrieval in prefetch().

        Previously this cached results from the previous turn for the next turn,
        but prefetch() now does a fresh time-decay search on the current query
        at each turn start, making the stale cache unnecessary.
        """
        pass

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "") -> None:
        """Send the turn to Mem0 for server-side fact extraction (non-blocking).

        Pre-filters:
        - P0-1: skip turns where user_content < 10 chars (noise)
        - P0-2: skip system garbage patterns
        - P1-1: deduplication — search before write, skip if score >= 0.9
        """
        if self._is_breaker_open():
            return

        # P0-1: skip turns where user said nothing substantive
        # Check user_content only — assistant reply length is irrelevant.
        # If user just said "可以"/"查一下", there's nothing worth extracting.
        stripped_user = user_content.strip()
        if len(stripped_user) < 10:
            logger.debug("Mem0 skip: user content too short (%d chars)", len(stripped_user))
            with self._monit_lock:
                self._monit["short_skip"] += 1
            self._record_success()
            return

        def _sync():
            try:
                client = self._get_client()
                messages = [
                    {"role": "user", "content": user_content},
                    {"role": "assistant", "content": assistant_content},
                ]

                # P0-2: filter system garbage
                GARBAGE_PATTERNS = (
                    "review the conversation above",
                    "conversation above",
                    "above and consider saving",
                    "[system note",
                    "system note:",
                    "[note: model was just switched",
                    "note: model was just switched",
                    "your previous turn was interrupted",
                    "## mem0 memory",
                    "| --- |",  # markdown table row
                    "查完了。情况更新",
                    "prefetch 注入了但是",
                )
                # P0-2: filter system garbage — check BOTH user and assistant content
                combined_lower = (user_content + "\n" + assistant_content).lower()
                if any(p in combined_lower for p in GARBAGE_PATTERNS):
                    logger.debug("Mem0 skip: system garbage detected in turn")
                    with self._monit_lock:
                        self._monit["garbage_skip"] += 1
                    self._record_success()
                    return

                # P1-1: check for near-duplicate before writing
                # ⑩ Only use user_content for dedup (was user+assistant combined)
                dedup_threshold = 0.9
                try:
                    results = client.search(query=user_content, top_k=1, rerank=False)
                    items = self._unwrap_results(results)
                    if items:
                        top = items[0]
                        score = top.get("score", 0)
                        if score >= dedup_threshold:
                            logger.debug(
                                "Mem0 dedup skip: score=%.3f >= %.2f, id=%s",
                                score, dedup_threshold, top.get("id"),
                            )
                            with self._monit_lock:
                                self._monit["dedup_skip"] += 1
                            self._record_success()
                            return
                except Exception as e:
                    # Dedup check failed — proceed with write rather than skip
                    logger.warning("Mem0 dedup check failed, writing anyway: %s", e)

                # Server-side turn ingestion gate extracts candidate memories,
                # filters/reviews them, dedups, then commits only active facts.
                client.ingest_turn(user_content, assistant_content, session_id=session_id)
                self._record_success()
                with self._monit_lock:
                    self._monit["write_ok"] += 1
                logger.debug("Mem0 sync done for turn")
            except Exception as e:
                self._record_failure()
                with self._monit_lock:
                    self._monit["write_fail"] += 1
                logger.warning("Mem0 self-hosted sync failed: %s", e)

        # ⑦ Drop strategy: if previous sync is still running, drop the new one
        # rather than blocking for 5s or creating racing threads.
        if self._sync_thread and self._sync_thread.is_alive():
            with self._monit_lock:
                self._monit["short_skip"] += 1  # reuse counter as "dropped"
            logger.debug("Mem0 sync dropped: previous turn still processing")
            return

        self._sync_thread = threading.Thread(target=_sync, daemon=True, name="mem0-selfhosted-sync")
        self._sync_thread.start()

    def _mmr_select(
        self,
        items: list,
        top_n: int = 5,
        lambda_param: float = 0.7,
    ) -> list:
        """Maximal Marginal Relevance selection.

        Greedy pick: each step chooses the item with highest
            lambda * relevance_score - (1-lambda) * max_similarity_to_selected

        This forces diversity: even if items 2-5 have lower individual scores,
        they get picked if they cover different topics from item 1.

        Args:
            items: reranked items with ``_combined`` score and ``memory`` text.
            top_n: how many to return.
            lambda_param: 1.0 = pure relevance (no diversity), 0.0 = pure diversity.
        """
        if len(items) <= top_n:
            return items

        # Pre-compute text overlap matrix (Jaccard on character bigrams)
        def _bigrams(text: str) -> set:
            t = text[:100]  # only first 100 chars for speed
            return {t[i : i + 2] for i in range(len(t) - 1)} if len(t) > 1 else {t}

        bigram_sets = [_bigrams(it.get("memory", "")) for it in items]

        def _jaccard(i: int, j: int) -> float:
            a, b = bigram_sets[i], bigram_sets[j]
            if not a or not b:
                return 0.0
            return len(a & b) / len(a | b)

        selected_indices: list[int] = []
        remaining = set(range(len(items)))

        # First pick: highest _combined score
        best = max(remaining, key=lambda i: items[i].get("_combined", 0))
        selected_indices.append(best)
        remaining.discard(best)

        # Greedy MMR picks
        while len(selected_indices) < top_n and remaining:
            best_score = -1.0
            best_idx = next(iter(remaining))

            for idx in remaining:
                relevance = items[idx].get("_combined", 0)
                max_sim = max(
                    _jaccard(idx, si) for si in selected_indices
                )
                mmr = lambda_param * relevance - (1 - lambda_param) * max_sim
                if mmr > best_score:
                    best_score = mmr
                    best_idx = idx

            selected_indices.append(best_idx)
            remaining.discard(best_idx)

        return [items[i] for i in selected_indices]

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [PROFILE_SCHEMA, SEARCH_SCHEMA, CONCLUDE_SCHEMA, SEARCH_TIME_SCHEMA]

    def _rerank_by_recency(
        self,
        items: list,
        decay_days: float = 14.0,
        semantic_weight: float = 0.7,
    ) -> list:
        """Rerank items by blending semantic score + exponential time decay.

        Combined score = semantic_weight * norm_semantic
                   + (1 - semantic_weight) * recency_decay
        where recency_decay = 0.5 ** (days_ago / decay_days)
        """
        import datetime, math

        now = datetime.datetime.now(datetime.timezone.utc)
        scored = []
        max_semantic = max((r.get("score", 0) for r in items), default=1.0)

        for r in items:
            sem = r.get("score", 0) / max_semantic if max_semantic else 0

            created_str = r.get("created_at", "")
            try:
                if created_str:
                    created = datetime.datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                else:
                    created = now
            except Exception:
                created = now

            days_ago = (now - created).total_seconds() / 86400.0
            recency = 0.5 ** (days_ago / decay_days)

            combined = semantic_weight * sem + (1 - semantic_weight) * recency
            scored.append({**r, "_combined": combined, "_days_ago": round(days_ago, 1)})

        scored.sort(key=lambda x: x["_combined"], reverse=True)
        return scored

    def handle_tool_call(self, tool_name: str, args: dict, **kwargs) -> str:
        if self._is_breaker_open():
            return tool_error("Mem0 API temporarily unavailable (multiple consecutive failures). Will retry automatically.")

        try:
            client = self._get_client()
        except Exception as e:
            return tool_error(str(e))

        if tool_name == "mem0_profile":
            try:
                # Direct Qdrant scroll — bypasses Mem0 search (which would
                # embed an empty query and return arbitrary/empty results).
                # scroll_all returns list[{id, memory, created_at, score}] directly.
                memories = client.scroll_all()
                self._record_success()
                if not memories:
                    return json.dumps({"result": "No memories stored yet."})
                lines = [m.get("memory", "") for m in memories if m.get("memory")]
                return json.dumps({"result": "\n".join(lines), "count": len(lines)})
            except httpx.HTTPStatusError as e:
                self._record_failure()
                return tool_error(f"Mem0 server error: {e.response.status_code}")
            except Exception as e:
                self._record_failure()
                return tool_error(f"Failed to fetch profile: {e}")

        elif tool_name == "mem0_search":
            query = args.get("query", "")
            if not query:
                return tool_error("Missing required parameter: query")
            rerank = args.get("rerank", False)
            top_k = min(int(args.get("top_k", 10)), 50)
            search_mode = args.get("search_mode")
            try:
                results = client.search(query=query, top_k=top_k, rerank=rerank,
                                        search_mode=search_mode)
                items = self._unwrap_results(results)
                self._record_success()
                if not items:
                    return json.dumps({"result": "No relevant memories found."})
                formatted = [{"memory": r.get("memory", ""), "score": r.get("score", 0)} for r in items]
                return json.dumps({
                    "results": formatted,
                    "count": len(formatted),
                    "search_mode": results.get("search_mode"),
                    "route": results.get("route"),
                })
            except httpx.HTTPStatusError as e:
                self._record_failure()
                return tool_error(f"Mem0 server error: {e.response.status_code}")
            except Exception as e:
                self._record_failure()
                return tool_error(f"Search failed: {e}")

        elif tool_name == "mem0_conclude":
            conclusion = args.get("conclusion", "")
            if not conclusion:
                return tool_error("Missing required parameter: conclusion")
            try:
                memory_type = args.get("memory_type") or "consolidated_fact"
                client.add([{"role": "user", "content": conclusion}], infer=False, memory_type=memory_type)
                self._record_success()
                return json.dumps({"result": "Fact stored."})
            except httpx.HTTPStatusError as e:
                self._record_failure()
                return tool_error(f"Mem0 server error: {e.response.status_code}")
            except Exception as e:
                self._record_failure()
                return tool_error(f"Failed to store: {e}")

        elif tool_name == "mem0_search_recent":
            query = args.get("query", "")
            if not query:
                return tool_error("Missing required parameter: query")
            top_k = min(int(args.get("top_k", 10)), 50)
            decay_days = float(args.get("decay_days", 14.0))
            rerank_weight = float(args.get("rerank_weight", 0.7))
            semantic_weight = max(0.0, min(1.0, rerank_weight))

            try:
                # Step 1: semantic search via Mem0
                results = client.search(query=query, top_k=top_k, rerank=False)
                items = self._unwrap_results(results)
                if not items:
                    return json.dumps({"result": "No relevant memories found."})

                # Step 2: batch fetch created_at via Qdrant POST (was scroll limit=100)
                ids_to_fetch = [r.get("id") for r in items if r.get("id")]
                id_to_item = {r.get("id"): r for r in items}

                if ids_to_fetch:
                    qdrant_url = self._host.replace(":8000", ":6333")
                    collection = self._get_collection()
                    qdrant_client = httpx.Client(timeout=15.0)
                    try:
                        resp = qdrant_client.post(
                            f"{qdrant_url}/collections/{collection}/points",
                            json={"ids": ids_to_fetch, "with_payload": True},
                        )
                        if resp.status_code == 200:
                            for point in resp.json().get("result", []):
                                pid = point.get("id")
                                payload = point.get("payload", {})
                                if pid in id_to_item:
                                    id_to_item[pid]["created_at"] = payload.get("created_at", "")
                    finally:
                        qdrant_client.close()

                # Step 3: rerank by recency + semantic
                reranked = self._rerank_by_recency(
                    list(id_to_item.values()),
                    decay_days=decay_days,
                    semantic_weight=semantic_weight,
                )

                self._record_success()
                formatted = [{
                    "memory": r.get("memory", ""),
                    "score": round(r.get("score", 0), 4),
                    "days_ago": r.get("_days_ago"),
                    "combined_score": round(r.get("_combined", 0), 4),
                } for r in reranked]
                return json.dumps({"results": formatted, "count": len(formatted)})
            except httpx.HTTPStatusError as e:
                self._record_failure()
                return tool_error(f"Mem0 server error: {e.response.status_code}")
            except Exception as e:
                self._record_failure()
                return tool_error(f"Search with recency failed: {e}")

        return tool_error(f"Unknown tool: {tool_name}")

    def shutdown(self) -> None:
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=5.0)
        with self._client_lock:
            if self._client:
                self._client.close()
                self._client = None


def register(ctx) -> None:
    """Register Mem0 Self-Hosted as a memory provider plugin."""
    ctx.register_memory_provider(Mem0SelfHostedProvider())
