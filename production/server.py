"""
Mem0 Server v9 — Aliyun Embedding Fallback + Fixed extract_facts
=================================================================
基于 v8，新增:
- Aliyun DashScope embedding fallback: 主embedding超时时自动
  用阿里云text-embedding-v3重新embed + 直搜Qdrant
- 修复 extract_facts 中 user_contents 未定义的 NameError
"""

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from mem0 import Memory
from typing import List, Optional, Dict, Any
import os
import json
import traceback
import asyncio
import concurrent.futures
import sys
import time
import httpx
import re
import collections
import math
import hashlib

# Shared thread pool for blocking SDK calls (embedding).
_embed_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
_fallback_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
_EVAL_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_EVAL_HISTORY: List[Dict[str, Any]] = []
EVAL_TTL_SECONDS = int(os.getenv("MEM0_MONIT_EVAL_TTL_SECONDS", "900"))

CANARY_EVAL_CASES = [
    {
        "name": "shared_mem0",
        "query": "Hermes Codex 共享记忆 mem0",
        "terms": ["Hermes", "mem0", "记忆"],
        "min_matches": 2,
    },
    {
        "name": "hermes_desktop_backend",
        "query": "Hermes Desktop v0.17 v0.16 后端",
        "terms": ["Hermes", "v0.17", "v0.16"],
        "min_matches": 2,
    },
    {
        "name": "wey_gu_nowledge_mem",
        "query": "wey_gu Nowledge Mem Hermes 误判",
        "terms": ["wey_gu", "Nowledge", "Hermes"],
        "min_matches": 2,
    },
    {
        "name": "mem0_section",
        "query": "Mem0 独立一大节",
        "terms": ["Mem0", "独立", "一大节"],
        "min_matches": 2,
    },
    {
        "name": "hermes_agent_production",
        "query": "Hermes Agent 生产任务",
        "terms": ["Hermes", "Agent", "生产"],
        "min_matches": 2,
    },
]

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Monit: structured metric log ---
MONIT_FILE = os.getenv("MEM0_MONIT_FILE", "/app/mem0_monit.jsonl")
MONIT_MAX_LINES = 5000
MONITOR_DIR = os.getenv("MEM0_MONITOR_DIR", "/app/monitor")
JOURNAL_DIR = os.getenv("MEM0_JOURNAL_DIR", os.path.join(os.path.dirname(__file__), "journal"))
SESSION_BUFFER_DIR = os.path.join(JOURNAL_DIR, "session_buffers")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


SESSION_BUFFER_ENABLED = os.getenv("MEM0_SESSION_BUFFER_ENABLED", "1").lower() not in {"0", "false", "no"}
SESSION_BOUNDARY_TURNS = max(1, _env_int("MEM0_SESSION_BOUNDARY_TURNS", 4))
SESSION_BOUNDARY_CHARS = max(200, _env_int("MEM0_SESSION_BOUNDARY_CHARS", 3000))
SESSION_BUFFER_MAX_TURNS = max(SESSION_BOUNDARY_TURNS, _env_int("MEM0_SESSION_BUFFER_MAX_TURNS", 12))
SESSION_EXTRACT_MAX_CHARS = max(1000, _env_int("MEM0_SESSION_EXTRACT_MAX_CHARS", 12000))

if os.path.isdir(MONITOR_DIR):
    app.mount("/monitor", StaticFiles(directory=MONITOR_DIR, html=True), name="monitor")


def _write_monit(entry: dict):
    """Append one JSON line to the monit file. Rotates when > MONIT_MAX_LINES."""
    entry["_ts"] = time.time()
    try:
        # Rotate if too many lines — keep the last MONIT_MAX_LINES/2
        try:
            with open(MONIT_FILE) as f:
                lines = f.readlines()
            if len(lines) > MONIT_MAX_LINES:
                keep = MONIT_MAX_LINES // 2
                with open(MONIT_FILE, "w") as f:
                    f.writelines(lines[-keep:])
        except (FileNotFoundError, OSError):
            pass
        with open(MONIT_FILE, "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass  # monit failures are non-fatal


def _monit_timestamp(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


def _content_sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _safe_session_key(*parts: str) -> str:
    raw = "::".join(str(part or "") for part in parts) or "session"
    digest = _content_sha256(raw)[:16]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip(".-")[:80] or "session"
    return f"{slug}-{digest}"


def _append_jsonl(path: str, entry: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _session_buffer_path(user_id: str, agent_id: str, session_key: str) -> str:
    filename = _safe_session_key(user_id, agent_id, session_key) + ".json"
    return os.path.join(SESSION_BUFFER_DIR, filename)


def _load_session_buffer(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("turns"), list):
            return data
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass
    now = time.time()
    return {"created_at": now, "updated_at": now, "turns": []}


def _save_session_buffer(path: str, buffer: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp-{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(buffer, f, ensure_ascii=False)
    os.replace(tmp_path, path)


def _clear_session_buffer(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _append_session_turn(
    user_id: str,
    agent_id: str,
    session_key: str,
    user_content: str,
    assistant_content: str,
    source: str,
) -> Dict[str, Any]:
    path = _session_buffer_path(user_id, agent_id, session_key)
    buffer = _load_session_buffer(path)
    turns = list(buffer.get("turns") or [])
    turns.append({
        "ts": time.time(),
        "user": user_content,
        "assistant": assistant_content,
        "source": source,
    })
    if len(turns) > SESSION_BUFFER_MAX_TURNS:
        turns = turns[-SESSION_BUFFER_MAX_TURNS:]
    buffer.update({"updated_at": time.time(), "turns": turns})
    _save_session_buffer(path, buffer)
    buffer["path"] = path
    return buffer


def _is_low_signal_boundary_turn(user_content: str) -> bool:
    compact = re.sub(r"[\s，。！？,.!?]+", "", user_content or "").lower()
    if not compact:
        return True
    exact_terms = {
        "可以", "继续", "试试", "下一步", "好", "好的", "行", "嗯", "对", "没错",
        "先这样", "可以继续", "继续吧", "试试看", "go", "ok", "yes", "done",
    }
    if compact in exact_terms:
        return True
    return bool(re.fullmatch(r"(可以|继续|试试|下一步|好的?|行|嗯|ok|go|yes|继续吧).{0,6}", compact))


def _topic_terms(text: str) -> set:
    raw_tokens = re.findall(r"[A-Za-z][A-Za-z0-9_.:/@+-]{2,}|[\u4e00-\u9fff]{2,6}", text or "")
    stop = {
        "用户", "助手", "助理", "这个", "那个", "可以", "继续", "试试", "下一步", "现在",
        "我们", "你来", "进行", "开始", "处理", "问题", "内容", "一下", "一个", "需要",
        "turn", "user", "assistant", "the", "and", "with", "for", "this", "that",
    }
    return {
        token.lower()
        for token in raw_tokens
        if len(token.strip()) >= 2 and token.lower() not in stop
    }


def _is_session_topic_shift(existing_turns: List[Dict[str, Any]], user_content: str, assistant_content: str) -> bool:
    if len(existing_turns) < 2 or _is_low_signal_boundary_turn(user_content):
        return False
    previous_text = "\n".join(
        f"{turn.get('user') or ''}\n{turn.get('assistant') or ''}"
        for turn in existing_turns[-SESSION_BUFFER_MAX_TURNS:]
    )
    previous_terms = _topic_terms(previous_text)
    current_terms = _topic_terms(f"{user_content}\n{assistant_content}")
    if len(previous_terms) < 3 or len(current_terms) < 2:
        return False
    overlap = len(previous_terms & current_terms) / max(1, min(len(previous_terms), len(current_terms)))
    strong_markers = ("换个话题", "新问题", "另一个", "转到", "再聊")
    topic_markers = strong_markers + (
        "另外", "接下来", "下面我们", "然后我们", "现在处理", "开始处理", "再看", "关于",
    )
    has_strong_marker = any(marker in (user_content or "") for marker in strong_markers)
    has_marker = has_strong_marker or any(marker in (user_content or "") for marker in topic_markers)
    has_named_token = any(re.search(r"[A-Za-z][A-Za-z0-9_.:/@+-]{3,}", term) for term in current_terms)
    if has_strong_marker and (has_named_token or overlap < 0.50):
        return True
    if overlap >= 0.20:
        return False
    return has_marker or has_named_token


def _session_boundary_reason(buffer: Dict[str, Any], user_content: str, assistant_content: str) -> Optional[str]:
    turns = buffer.get("turns") or []
    lower_user = (user_content or "").lower()
    explicit_terms = ("记一下", "帮我记", "写入记忆", "总结一下", "收尾", "可以了", "done", "wrap up")
    if any(term in lower_user for term in explicit_terms):
        return "explicit"
    if _is_low_signal_boundary_turn(user_content):
        return None
    if len(turns) >= SESSION_BOUNDARY_TURNS:
        return "turn_count"
    total_chars = sum(len((turn.get("user") or "") + (turn.get("assistant") or "")) for turn in turns)
    if total_chars >= SESSION_BOUNDARY_CHARS:
        return "char_count"
    return None


def _render_session_buffer_for_extraction(turns: List[Dict[str, Any]]) -> str:
    lines = ["同一段会话的连续片段如下。只提取跨轮稳定、可复用的事实或偏好，忽略临时同意、询问、进度和一次性操作。"]
    for idx, turn in enumerate(turns, 1):
        user_text = re.sub(r"\s+", " ", str(turn.get("user") or "").strip())
        assistant_text = re.sub(r"\s+", " ", str(turn.get("assistant") or "").strip())
        if user_text:
            lines.append(f"Turn {idx} User: {user_text}")
        if assistant_text:
            lines.append(f"Turn {idx} Assistant: {assistant_text}")
    rendered = "\n".join(lines)
    if len(rendered) > SESSION_EXTRACT_MAX_CHARS:
        rendered = rendered[-SESSION_EXTRACT_MAX_CHARS:]
    return rendered


def _write_ingest_journal(
    *,
    user_id: str,
    agent_id: str,
    session_id: str,
    run_id: Optional[str],
    source: str,
    user_content: str,
    assistant_content: str,
    result: Dict[str, Any],
    boundary: Dict[str, Any],
    elapsed: float,
    redacted: bool = False,
    error: Optional[str] = None,
) -> None:
    entry: Dict[str, Any] = {
        "ts": time.time(),
        "event": "ingest_turn",
        "user_id": user_id,
        "agent_id": agent_id,
        "session_id": session_id,
        "run_id": run_id,
        "source": source,
        "boundary": boundary,
        "elapsed": elapsed,
        "result_counts": {
            "committed": len(result.get("committed") or []),
            "rejected": len(result.get("rejected") or []),
            "review": len(result.get("review") or []),
            "noop": len(result.get("noop") or []),
        },
    }
    if redacted:
        entry["redacted"] = True
        entry["content_hash"] = _content_sha256(f"{user_content}\n{assistant_content}")
        entry["content_lengths"] = {
            "user": len(user_content or ""),
            "assistant": len(assistant_content or ""),
        }
    else:
        entry["user_content"] = user_content
        entry["assistant_content"] = assistant_content
    if error:
        entry["error"] = error[:500]
    path = os.path.join(JOURNAL_DIR, time.strftime("%Y-%m-%d") + ".jsonl")
    _append_jsonl(path, entry)


def _read_monit_entries() -> List[Dict[str, Any]]:
    if not os.path.exists(MONIT_FILE):
        return []
    entries: List[Dict[str, Any]] = []
    with open(MONIT_FILE) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = float(entry.get("_ts", 0) or 0)
            if ts and "timestamp" not in entry:
                entry["timestamp"] = _monit_timestamp(ts)
            entries.append(entry)
    return entries


def _monit_stats(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(entries)
    search_ok = sum(1 for e in entries if e.get("event") == "search_ok")
    primary_fail = sum(1 for e in entries if e.get("event") == "search_primary_fail")
    fallback_ok = sum(1 for e in entries if e.get("event") == "search_fallback_ok")
    fallback_fail = sum(1 for e in entries if e.get("event") == "search_fallback_fail")
    add_ok = sum(1 for e in entries if e.get("event") == "add")
    add_err = sum(1 for e in entries if e.get("event") == "add_error")
    add_filtered = sum(int(e.get("filtered") or 0) for e in entries if e.get("event") == "add_filtered")
    write_filter_errors = sum(1 for e in entries if e.get("event") == "write_filter_error")
    add_timeouts = sum(1 for e in entries if e.get("event") == "add_timeout")
    add_llm_timeouts = sum(1 for e in entries if e.get("event") in {"add_llm_timeout", "add_llm_fallback"})
    ok_elapsed = [float(e.get("elapsed", 0) or 0) for e in entries if e.get("event") == "search_ok"]
    add_elapsed = [float(e.get("elapsed", 0) or 0) for e in entries if e.get("event") == "add"]
    route_counts = collections.Counter(
        e.get("route") or "vector"
        for e in entries
        if e.get("event") in {"search_ok", "search_fallback_ok"}
    )

    return {
        "total_events": total,
        "searches": search_ok,
        "primary_fails": primary_fail,
        "fallback_ok": fallback_ok,
        "fallback_fail": fallback_fail,
        "adds": add_ok,
        "add_errs": add_err,
        "avg_search_elapsed_s": round(sum(ok_elapsed) / len(ok_elapsed), 3) if ok_elapsed else 0,
        "search_total": search_ok,
        "search_primary_fails": primary_fail,
        "search_fallback_ok": fallback_ok,
        "search_fallback_fail": fallback_fail,
        "search_avg_latency": round(sum(ok_elapsed) / len(ok_elapsed), 3) if ok_elapsed else 0,
        "add_total": add_ok,
        "add_errors": add_err,
        "add_filtered": add_filtered,
        "write_filter_errors": write_filter_errors,
        "add_timeouts": add_timeouts,
        "add_llm_timeouts": add_llm_timeouts,
        "add_avg_latency": round(sum(add_elapsed) / len(add_elapsed), 3) if add_elapsed else 0,
        "route_counts": {
            "vector": int(route_counts.get("vector", 0)),
            "hybrid": int(route_counts.get("hybrid", 0)),
        },
    }


def _write_funnel(entries: List[Dict[str, Any]]) -> Dict[str, int]:
    add_events = [e for e in entries if e.get("event") == "add"]
    write_attempts = len(add_events)
    filtered_events = [e for e in entries if e.get("event") == "add_filtered"]
    filtered = sum(int(e.get("filtered") or 0) for e in filtered_events)
    if not filtered_events:
        filtered = sum(int(e.get("filtered") or 0) for e in add_events if e.get("filtered"))
    filtered = max(0, filtered)
    write_fail = sum(1 for e in entries if e.get("event") in {"add_error", "write_filter_error"})
    sync_drop = sum(1 for e in entries if e.get("event") in {"add_timeout", "add_llm_timeout", "add_llm_fallback"})
    return {
        "write_ok": max(0, write_attempts - filtered),
        "write_fail": write_fail,
        "short_skip": sum(1 for e in entries if e.get("event") == "short_skip"),
        "garbage_skip": filtered,
        "dedup_skip": sum(1 for e in entries if e.get("event") == "dedup_skip"),
        "sync_drop": sync_drop,
        "write_attempts": write_attempts,
    }


def _ingest_funnel(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    ingest_events = [e for e in entries if e.get("event") == "ingest_turn"]
    committed = sum(int(e.get("committed") or 0) for e in ingest_events)
    rejected = sum(int(e.get("rejected") or 0) for e in ingest_events)
    review = sum(int(e.get("review") or 0) for e in ingest_events)
    noop = sum(int(e.get("noop") or 0) for e in ingest_events)
    candidate_count = sum(int(e.get("candidate_count") or 0) for e in ingest_events)
    elapsed = [float(e.get("elapsed") or 0) for e in ingest_events if e.get("elapsed") is not None]
    reasons = collections.Counter(
        str(e.get("reason") or "unspecified")
        for e in ingest_events
        if int(e.get("noop") or 0) > 0
    )
    return {
        "turns": len(ingest_events),
        "candidate_count": candidate_count,
        "committed": committed,
        "rejected": rejected,
        "review": review,
        "noop": noop,
        "commit_rate": round(committed / candidate_count, 4) if candidate_count else 0,
        "avg_latency": round(sum(elapsed) / len(elapsed), 3) if elapsed else 0,
        "noop_reasons": dict(reasons),
    }


# --- Force Env Vars ---
if os.getenv("MEM0_LLM_BASE_URL"):
    os.environ["OPENAI_BASE_URL"] = os.getenv("MEM0_LLM_BASE_URL")

# Configuration
QDRANT_HOST = os.getenv("QDRANT_HOST", "qdrant")
QDRANT_PORT = int(os.getenv("QDRANT_PORT", "6333"))
COLLECTION = os.getenv("MEM0_COLLECTION", "memory_qwen3")
EMBEDDER_MODEL = os.getenv("MEM0_EMBEDDER_MODEL", "BAAI/bge-m3")
EMBEDDER_DIMS = int(os.getenv("MEM0_EMBEDDING_DIMS", "1024"))
EMBEDDER_API_KEY = os.getenv("OPENAI_API_KEY", "")
# Aliyun DashScope fallback
ALIYUN_EMBEDDER_API_KEY = os.getenv("ALIYUN_EMBEDDER_API_KEY", "")
if not ALIYUN_EMBEDDER_API_KEY:
    # Fallback: read from .env file directly (for docker-compose 1.29.2 compat)
    try:
        with open(os.path.join(os.path.dirname(__file__), ".env")) as f:
            for line in f:
                line = line.strip()
                if line.startswith("ALIYUN_EMBEDDER_API_KEY="):
                    ALIYUN_EMBEDDER_API_KEY = line.split("=", 1)[1].strip().strip("\"'")
                    break
    except Exception:
        pass
ALIYUN_EMBEDDER_BASE_URL = os.getenv("ALIYUN_EMBEDDER_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")


def _aliyun_embed(text: str) -> list[float]:
    """Embed text using Aliyun DashScope text-embedding-v3 (1024 dim)."""
    resp = httpx.post(
        f"{ALIYUN_EMBEDDER_BASE_URL}/embeddings",
        headers={
            "Authorization": f"Bearer {ALIYUN_EMBEDDER_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": "text-embedding-v3",
            "input": text,
            "dimensions": EMBEDDER_DIMS,
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["data"][0]["embedding"]


def _qdrant_filter(user_id: str, filters: Optional[Dict[str, Any]] = None,
                   agent_id: Optional[str] = None, run_id: Optional[str] = None) -> dict:
    must = [{"key": "user_id", "match": {"value": user_id}}]
    if agent_id:
        must.append({"key": "agent_id", "match": {"value": agent_id}})
    if run_id:
        must.append({"key": "run_id", "match": {"value": run_id}})
    for key, value in (filters or {}).items():
        if isinstance(value, (str, int, float, bool)):
            must.append({"key": key, "match": {"value": value}})
    return {"must": must}


def _trim_results(result: dict, top_k: int, threshold: Optional[float] = None) -> dict:
    items = list(result.get("results", []))
    if threshold is not None:
        items = [item for item in items if float(item.get("score", 0) or 0) >= threshold]
    result["results"] = items[:top_k]
    return result


def _search_qdrant_with_vector(
    vec: list[float],
    user_id: str,
    top_k: int,
    filters: Optional[Dict[str, Any]] = None,
    threshold: Optional[float] = None,
    agent_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> dict:
    """Direct Qdrant vector search, returning results in Mem0-compatible format."""
    qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
    payload = {
        "vector": vec,
        "limit": top_k,
        "with_payload": True,
        "with_vector": False,
        "filter": _qdrant_filter(user_id, filters, agent_id, run_id),
    }
    if threshold is not None:
        payload["score_threshold"] = threshold
    resp = httpx.post(
        f"{qdrant_url}/collections/{COLLECTION}/points/search",
        json=payload,
        timeout=10.0,
    )
    resp.raise_for_status()
    qdrant_results = resp.json()["result"]

    results = []
    for p in qdrant_results:
        pid = p["id"]
        pl = p["payload"] or {}
        score = p["score"]
        results.append({
            "id": str(pid),
            "score": score,
            "memory": pl.get("data", ""),
            "hash": pl.get("hash", ""),
            "user_id": pl.get("user_id", user_id),
            "created_at": pl.get("created_at", ""),
        })
    return {"results": results}


MINIMAL_EXTRACTION_PROMPT = """You distill conversations into durable facts. Extract ONLY what will matter weeks from now — decisions, corrections, discoveries, preferences, technical facts. Return {"facts": ["fact1", ...]} or {"facts": []}.

=== FEW-SHOT EXAMPLES ===

Input: 可以
Output: {"facts": []}

Input: 现在注入的内容是什么
Output: {"facts": []}

Input: 我没看到，是你提的
Output: {"facts": []}

Input: 行，那就这么办吧
Output: {"facts": []}

Input: 助理询问今日原创帖方向或是否取消
Output: {"facts": []}

Input: 用户同意先由助手修改，然后尝试
Output: {"facts": []}

Input: 下一步不是继续换 UA
Output: {"facts": []}

Input: 今天引用转发的额度用完了
Output: {"facts": []}

Input: memory.md当前使用85.0%，未超容量，剩余421字符余量
Output: {"facts": []}

Input: MEMORY.md 清理过期调试细节可省 ~800 tokens
Output: {"facts": []}

Input: 轮换 API Key / 地域切换 短期缓解但很快被封
Output: {"facts": []}

Input: 用户对当前singbox代理链选择方式不满意
Output: {"facts": []}

Input: sync_turn的变量顺序bug导致garbage filter和dedup全部崩溃，nameerror被except吞掉。
Output: {"facts": ["sync_turn的变量顺序bug导致garbage filter和dedup静默崩溃：search_text在使用前未定义"]}

=== QUALITY RULES ===
- Each fact: self-contained, 15-120 chars, ONE piece of information
- Condense long discussions to their key takeaway — never copy verbatim
- Replace pronouns with names: "他说X" -> "Master说X"
- Never store assistant/user process narration, daily quota/status, capacity snapshots, or context-dependent fragments
- Never store token-budget/cost-saving cleanup estimates such as "X can save ~N tokens"
- If nothing qualifies: {"facts": []}
- Match the conversation's language

Conversation:"""
config = {
    "vector_store": {
        "provider": "qdrant",
        "config": {
            "collection_name": COLLECTION,
            "host": QDRANT_HOST,
            "port": QDRANT_PORT,
            "embedding_model_dims": EMBEDDER_DIMS,
        }
    },
    "llm": {
        "provider": "openai",
        "config": {
            "model": os.getenv("MEM0_LLM_MODEL", "Qwen/Qwen3-32B"),
            "api_key": os.getenv("OPENAI_API_KEY"),
            "max_tokens": 2000,
        }
    },
    "embedder": {
        "provider": "openai",
        "config": {
            "model": EMBEDDER_MODEL,
            "api_key": EMBEDDER_API_KEY,
            "embedding_dims": EMBEDDER_DIMS,
        }
    },
    "custom_fact_extraction_prompt": MINIMAL_EXTRACTION_PROMPT,
}

print("Initializing Mem0...")
print(f"  Collection: {COLLECTION}")
print(f"  Dims: {EMBEDDER_DIMS}")
print(f"  LLM: {config['llm']['config']['model']}")
print(f"  Embedder: {EMBEDDER_MODEL}")

memory = Memory.from_config(config)

# --- Request Models ---

class Msg(BaseModel):
    role: str
    content: str


class AddReq(BaseModel):
    messages: List[Msg]
    user_id: str
    agent_id: Optional[str] = None
    run_id: Optional[str] = None
    memory_type: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    infer: Optional[bool] = True


class IngestTurnReq(BaseModel):
    user_id: str
    agent_id: Optional[str] = "hermes"
    run_id: Optional[str] = None
    session_id: Optional[str] = None
    user_content: str
    assistant_content: str
    source: Optional[str] = "hermes-sync-turn"
    metadata: Optional[Dict[str, Any]] = None


class SearchReq(BaseModel):
    query: str
    user_id: str
    agent_id: Optional[str] = None
    run_id: Optional[str] = None
    top_k: Optional[int] = 10
    fetch_k: Optional[int] = None
    bm25_k: Optional[int] = 80
    filters: Optional[Dict[str, Any]] = None
    threshold: Optional[float] = None
    rerank: Optional[bool] = True
    search_mode: Optional[str] = "vector"
    hybrid_alpha: Optional[float] = 0.55
    coverage_boost: Optional[float] = 0.02
    route_vector_threshold: Optional[float] = 0.60
    route_coverage_threshold: Optional[float] = 0.75


class RebuildReq(BaseModel):
    messages: List[Msg]
    user_id: str
    collection: Optional[str] = None


# --- Fact Extraction ---


def extract_facts_from_messages(messages: List[Dict], user_id: str) -> List[str]:
    """Distill conversation into durable facts using LLM."""
    import openai

    contents = []
    for m in messages:
        c = m.get("content", "").strip()
        if c:
            contents.append(c)

    if not contents:
        return []

    user_input = "\n".join(contents)

    fact_prompt_msgs = [
        {"role": "system", "content": MINIMAL_EXTRACTION_PROMPT},
        {"role": "user", "content": user_input},
    ]

    client = openai.OpenAI(
        api_key=os.getenv("OPENAI_API_KEY"),
        base_url=os.getenv("MEM0_LLM_BASE_URL", "https://api.openai.com/v1")
    )

    model_name = config["llm"]["config"]["model"]

    response = client.chat.completions.create(
        model=model_name,
        messages=fact_prompt_msgs,
        max_tokens=1500,
        temperature=0.1,
        response_format={"type": "json_object"}
    )

    raw = response.choices[0].message.content

    try:
        from mem0.memory.utils import extract_json
        raw_str = extract_json(raw)
        parsed = json.loads(raw_str)

        facts = parsed.get("facts", [])

        if isinstance(facts, str):
            facts = [facts]
        elif not isinstance(facts, list):
            facts = [str(facts)]

        facts = [f for f in facts if f and isinstance(f, str) and len(f) > 3]

        return facts

    except (json.JSONDecodeError, Exception) as e:
        print(f"[extract_facts] Parse failed: {e}")

    content_for_fallback = contents[0] if contents else ""
    if len(content_for_fallback) > 200:
        content_for_fallback = content_for_fallback[:200] + "..."
    return [content_for_fallback] if content_for_fallback else []


# --- Endpoints ---

SENSITIVE_MEMORY_RE = re.compile(
    r"(api[_-]?key\s*[:=]\s*\S+|bearer\s+[a-z0-9._-]{12,}|[a-z_-]*token\s*[:=]\s*[a-z0-9._-]{12,}|secret\s*[:=]\s*\S+|password\s*[:=]\s*\S+|passwd\s*[:=]\s*\S+|pwd\s*[:=]\s*\S+|密码\s*[:：=]\s*\S+|口令\s*[:：=]\s*\S+|私钥|密钥)",
    re.IGNORECASE,
)


def _validate_add_request(r: AddReq) -> None:
    text = "\n".join((m.content or "") for m in r.messages).strip()
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 8:
        raise HTTPException(
            status_code=400,
            detail="memory text is too short to be reusable",
        )
    if SENSITIVE_MEMORY_RE.search(text):
        raise HTTPException(
            status_code=400,
            detail="memory text looks like it may contain credentials or secrets",
        )


def _metadata_for_add(r: AddReq) -> Dict[str, Any]:
    metadata = dict(r.metadata or {})
    agent_id = r.agent_id or metadata.get("agent_id")
    run_id = r.run_id or metadata.get("run_id")
    memory_type = r.memory_type or metadata.get("memory_type")
    if agent_id:
        metadata.setdefault("agent_id", agent_id)
        metadata.setdefault("actor_id", agent_id)
    if run_id:
        metadata.setdefault("run_id", run_id)
    if memory_type:
        metadata.setdefault("memory_type", memory_type)
    metadata.setdefault("status", "active")
    return metadata


TOKEN_RE = re.compile(r"[A-Za-z0-9_.:/@+-]+|[\u4e00-\u9fff]{1,2}")


def _memory_text(payload: Dict[str, Any]) -> str:
    value = payload.get("data") or payload.get("memory") or payload.get("text") or ""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return str(parsed.get("text") or parsed.get("memory") or value)
            except json.JSONDecodeError:
                pass
    if isinstance(value, list):
        return "\n".join(str(item) for item in value)
    return str(value)


LOW_VALUE_HOT_PATTERNS = [
    re.compile(r"^(助理|助手)(询问|建议|提醒|表示|认为|需要|正在)"),
    re.compile(r"^用户(同意|选择|询问|要求|表示|希望|确认|决定|取消|让)"),
    re.compile(r"^用户对当前.{1,40}(不满意|不喜欢|有意见|觉得.*不好)$"),
    re.compile(r"^(那条|这个|这条|下一步|今天|明天|昨天)"),
    re.compile(r"^(轮换|更换|切换).{0,40}(API\s*Key|key|地域|地区|region).{0,60}(短期缓解|很快被封|被封|无效)", re.IGNORECASE),
    re.compile(r"(作废|额度用完|还剩.*条|不是继续换 UA|不再继续|当前使用\d+(\.\d+)?%|未超容量|剩余\d+字符|unstaged 状态)"),
    re.compile(r"^\d+个文件都是"),
]


LOW_VALUE_WRITE_PATTERNS = [
    re.compile(r"^(助理|助手)(询问|建议|提醒|表示|认为|需要|正在)"),
    re.compile(r"^用户(同意|选择|询问|要求|表示|希望|确认|决定|取消|让)"),
    re.compile(r"^用户对当前.{1,40}(不满意|不喜欢|有意见|觉得.*不好)$"),
    re.compile(r"^(那条|这个|这条|下一步)"),
    re.compile(r"^(轮换|更换|切换).{0,40}(API\s*Key|key|地域|地区|region).{0,60}(短期缓解|很快被封|被封|无效)", re.IGNORECASE),
    re.compile(r"^(今天|明天|昨天).*(额度|还剩|最多|量够|节奏|刷一次|建\s+Private|follow|回复|引用转发)"),
    re.compile(r"(作废|额度用完|还剩.*条|不是继续换 UA|不再继续)"),
    re.compile(r"(memory\.md|user\.md)当前使用\d+(\.\d+)?%，未超容量"),
    re.compile(r"(可省|节省|省下|减少).{0,40}~?\d+([,.]\d+)?\s*(tokens?|token|字符|上下文)", re.IGNORECASE),
    re.compile(r"(tokens?|token|上下文).{0,40}(可省|节省|省下|减少)", re.IGNORECASE),
    re.compile(r"^\d+个文件都是\s+unstaged\s+状态"),
]


INGEST_GARBAGE_PATTERNS = (
    "review the conversation above",
    "conversation above",
    "above and consider saving",
    "[system note",
    "system note:",
    "[note: model was just switched",
    "note: model was just switched",
    "your previous turn was interrupted",
    "## mem0 memory",
    "<memory-context>",
    "</memory-context>",
    "| --- |",
    "查完了。情况更新",
    "prefetch 注入了但是",
)

INGEST_REVIEW_PATTERNS = [
    re.compile(r"(明天|暂时|当前score|无需选择|不修改Pydantic|有\d+个备份可回滚|Codex脚本已多次修改)"),
    re.compile(r"^(今天|当前|下一步).*(处理|暂时|无需|score|状态)"),
]

INGEST_IMPLEMENTATION_PATTERNS = [
    re.compile(r"(server\.py|docker|scp|systemd|RUST_LOG|Qdrant|Mem0|mem0|KixDNS|kixdns|sing-box|DoH|geosite)", re.IGNORECASE),
    re.compile(r"(部署|端口|配置|源码|容器|备份|AST|prompt|metadata|payload|embedding|hybrid|monit)", re.IGNORECASE),
]


def _is_low_value_write_memory(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    compact = re.sub(r"\s+", "", stripped)
    if len(compact) < 8:
        return True
    return any(pattern.search(stripped) for pattern in LOW_VALUE_WRITE_PATTERNS)


def _is_ingest_garbage_turn(user_content: str, assistant_content: str) -> bool:
    combined_lower = f"{user_content}\n{assistant_content}".lower()
    return any(pattern in combined_lower for pattern in INGEST_GARBAGE_PATTERNS)


def _classify_ingest_candidate(text: str) -> str:
    stripped = (text or "").strip()
    if any(pattern.search(stripped) for pattern in INGEST_REVIEW_PATTERNS):
        return "manual_review"
    if any(pattern.search(stripped) for pattern in INGEST_IMPLEMENTATION_PATTERNS):
        return "implementation_note"
    return "extracted_fact"


def _candidate_rejection_reason(text: str) -> Optional[str]:
    stripped = (text or "").strip()
    compact = re.sub(r"\s+", "", stripped)
    if len(compact) < 8:
        return "too_short"
    if SENSITIVE_MEMORY_RE.search(stripped):
        return "sensitive"
    if _is_low_value_write_memory(stripped):
        return "low_value_pattern"
    return None


def _is_low_value_hot_memory(text: str, payload: Dict[str, Any]) -> bool:
    stripped = (text or "").strip()
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    status = payload.get("status") or metadata.get("status") or "unknown"
    memory_type = payload.get("memory_type") or metadata.get("memory_type") or "unknown"
    if status != "active":
        return True
    if memory_type in {"transient_note", "manual_review", "sensitive_review"}:
        return True
    return any(pattern.search(stripped) for pattern in LOW_VALUE_HOT_PATTERNS)


def _tokenize(text: str) -> List[str]:
    return [token.lower() for token in TOKEN_RE.findall(text or "")]


def _token_coverage(query_tokens: List[str], doc_tokens: List[str]) -> float:
    unique = set(query_tokens)
    if not unique:
        return 0.0
    doc_set = set(doc_tokens)
    return sum(1 for token in unique if token in doc_set) / len(unique)


def _normalize(scores: Dict[str, float]) -> Dict[str, float]:
    if not scores:
        return {}
    values = list(scores.values())
    lo = min(values)
    hi = max(values)
    if math.isclose(lo, hi):
        return {key: 1.0 for key in scores}
    return {key: (value - lo) / (hi - lo) for key, value in scores.items()}


def _reciprocal_rank(rank: Optional[int], k: int = 60) -> float:
    if rank is None:
        return 0.0
    return 1.0 / (k + rank)


def _scroll_qdrant_corpus(
    user_id: str,
    filters: Optional[Dict[str, Any]] = None,
    agent_id: Optional[str] = None,
    run_id: Optional[str] = None,
    limit: int = 5000,
) -> List[Dict[str, Any]]:
    qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
    points: List[Dict[str, Any]] = []
    offset = None
    while True:
        batch_limit = min(256, max(1, limit - len(points)))
        body = {
            "limit": batch_limit,
            "with_payload": True,
            "with_vector": False,
            "filter": _qdrant_filter(user_id, filters, agent_id, run_id),
        }
        if offset is not None:
            body["offset"] = offset
        resp = httpx.post(
            f"{qdrant_url}/collections/{COLLECTION}/points/scroll",
            json=body,
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()["result"]
        batch = data.get("points", [])
        for point in batch:
            payload = point.get("payload") or {}
            text = _memory_text(payload)
            if not text.strip():
                continue
            points.append({
                "id": str(point.get("id")),
                "text": text,
                "payload": payload,
                "tokens": _tokenize(text),
            })
        offset = data.get("next_page_offset")
        if offset is None or not batch or len(points) >= limit:
            break
    return points


def _bm25_scores(corpus: List[Dict[str, Any]], query: str, k1: float = 1.2, b: float = 0.75) -> Dict[str, float]:
    query_terms = _tokenize(query)
    if not query_terms or not corpus:
        return {}

    doc_freq = collections.Counter()
    term_freqs: Dict[str, collections.Counter] = {}
    lengths: Dict[str, int] = {}
    for doc in corpus:
        counts = collections.Counter(doc["tokens"])
        doc_id = doc["id"]
        term_freqs[doc_id] = counts
        lengths[doc_id] = len(doc["tokens"])
        for term in counts:
            doc_freq[term] += 1

    total_docs = len(corpus)
    avg_len = sum(lengths.values()) / max(1, total_docs)
    scores: Dict[str, float] = {}
    for doc in corpus:
        doc_id = doc["id"]
        score = 0.0
        doc_len = lengths[doc_id] or 1
        counts = term_freqs[doc_id]
        for term in query_terms:
            freq = counts.get(term, 0)
            if freq == 0:
                continue
            df = doc_freq.get(term, 0)
            idf = math.log(1 + (total_docs - df + 0.5) / (df + 0.5))
            denom = freq + k1 * (1 - b + b * doc_len / avg_len)
            score += idf * (freq * (k1 + 1)) / denom
        if score > 0:
            scores[doc_id] = score
    return scores


def _result_text(item: Dict[str, Any]) -> str:
    return str(item.get("memory") or item.get("data") or item.get("text") or "")


def _vector_as_ranked(vector_items: List[Dict[str, Any]], top_k: int) -> Dict[str, Any]:
    return {"results": vector_items[:top_k], "search_mode": "vector", "route": "vector"}


def _routed_hybrid_result(raw_result: Dict[str, Any], r: SearchReq, top_k: int, fetch_k: int) -> Dict[str, Any]:
    mode = (r.search_mode or "vector").lower()
    vector_items = list(raw_result.get("results", []))
    if mode != "routed":
        raw_result["results"] = vector_items[:top_k]
        raw_result["search_mode"] = "vector"
        raw_result["route"] = "vector"
        return raw_result

    corpus = _scroll_qdrant_corpus(r.user_id, r.filters, r.agent_id, r.run_id)
    by_id = {doc["id"]: doc for doc in corpus}
    query_tokens = _tokenize(r.query)

    bm25_scores = _bm25_scores(corpus, r.query)
    bm25_k = max(top_k, min(int(r.bm25_k or 80), 200))
    bm25_sorted = sorted(bm25_scores.items(), key=lambda row: row[1], reverse=True)[:bm25_k]
    bm25_rank = {doc_id: idx for idx, (doc_id, _) in enumerate(bm25_sorted, start=1)}
    bm25_top = dict(bm25_sorted)

    vector_scores: Dict[str, float] = {}
    vector_rank: Dict[str, int] = {}
    vector_by_id: Dict[str, Dict[str, Any]] = {}
    for idx, item in enumerate(vector_items[:fetch_k], start=1):
        doc_id = str(item.get("id") or "")
        if not doc_id:
            continue
        vector_scores[doc_id] = float(item.get("score", 0) or 0)
        vector_rank[doc_id] = idx
        vector_by_id[doc_id] = item

    vector_top_score = float(vector_items[0].get("score", 0) or 0) if vector_items else 0.0
    bm25_top_doc = by_id.get(bm25_sorted[0][0]) if bm25_sorted else None
    bm25_top_coverage = _token_coverage(query_tokens, (bm25_top_doc or {}).get("tokens") or [])
    use_hybrid = (
        vector_top_score < float(r.route_vector_threshold or 0.60)
        and bm25_top_coverage >= float(r.route_coverage_threshold or 0.75)
    )

    if not use_hybrid:
        result = _vector_as_ranked(vector_items, top_k)
        result["route_reason"] = {
            "vector_top_score": vector_top_score,
            "bm25_top_coverage": bm25_top_coverage,
        }
        return result

    candidates = set(vector_rank) | set(bm25_rank)
    ranked = []
    alpha = float(r.hybrid_alpha if r.hybrid_alpha is not None else 0.55)
    coverage_boost = float(r.coverage_boost if r.coverage_boost is not None else 0.02)
    for doc_id in candidates:
        doc = by_id.get(doc_id)
        vector_item = vector_by_id.get(doc_id)
        text = (doc or {}).get("text") or _result_text(vector_item or {})
        coverage = _token_coverage(query_tokens, (doc or {}).get("tokens") or _tokenize(text))
        score = (
            alpha * _reciprocal_rank(vector_rank.get(doc_id))
            + (1 - alpha) * _reciprocal_rank(bm25_rank.get(doc_id))
            + coverage_boost * coverage
        )
        payload = (doc or {}).get("payload") or {}
        ranked.append({
            "id": doc_id,
            "score": score,
            "memory": text,
            "hash": payload.get("hash") or (vector_item or {}).get("hash", ""),
            "user_id": payload.get("user_id") or (vector_item or {}).get("user_id", r.user_id),
            "created_at": payload.get("created_at") or (vector_item or {}).get("created_at", ""),
            "agent_id": payload.get("agent_id") or (vector_item or {}).get("agent_id"),
            "actor_id": payload.get("actor_id") or (vector_item or {}).get("actor_id"),
            "metadata": payload.get("metadata") or (vector_item or {}).get("metadata"),
            "hybrid": {
                "vector_rank": vector_rank.get(doc_id),
                "bm25_rank": bm25_rank.get(doc_id),
                "bm25_score": bm25_scores.get(doc_id, 0.0),
                "coverage": coverage,
            },
        })

    ranked.sort(key=lambda item: item["score"], reverse=True)
    return {
        "results": ranked[:top_k],
        "search_mode": "routed",
        "route": "hybrid",
        "route_reason": {
            "vector_top_score": vector_top_score,
            "bm25_top_coverage": bm25_top_coverage,
        },
    }


def _search_for_eval(r: SearchReq, top_k: int = 5, fetch_k: int = 40) -> Dict[str, Any]:
    raw = memory.search(
        r.query,
        user_id=r.user_id,
        agent_id=r.agent_id,
        run_id=r.run_id,
        limit=fetch_k,
        filters=r.filters,
        threshold=r.threshold,
        rerank=bool(r.rerank),
    )
    return _routed_hybrid_result(raw, r, top_k, fetch_k)


def _eval_match(result: Dict[str, Any], terms: List[str], min_matches: int) -> Dict[str, Any]:
    items = result.get("results", []) or []
    text = "\n".join(_result_text(item) for item in items[:5])
    lowered = text.lower()
    matched = [term for term in terms if str(term).lower() in lowered]
    top_item = items[0] if items else {}
    return {
        "hit": len(matched) >= int(min_matches or 1),
        "matched_terms": matched,
        "top_score": round(float(top_item.get("score", 0) or 0), 4),
        "top_text": _result_text(top_item)[:180],
        "route": result.get("route", result.get("search_mode", "vector")),
        "result_count": len(items),
    }


def _run_canary_eval(user_id: str, top_k: int = 5, fetch_k: int = 40) -> Dict[str, Any]:
    started = time.time()
    cases = []
    errors = []
    vector_hits = 0
    routed_hits = 0

    for case in CANARY_EVAL_CASES:
        row = {
            "name": case["name"],
            "query": case["query"],
            "terms": case["terms"],
            "min_matches": case.get("min_matches", 1),
        }
        for mode in ("vector", "routed"):
            req = SearchReq(
                query=case["query"],
                user_id=user_id,
                top_k=top_k,
                fetch_k=fetch_k,
                search_mode=mode,
                rerank=True,
            )
            try:
                result = _search_for_eval(req, top_k=top_k, fetch_k=fetch_k)
                matched = _eval_match(
                    result,
                    terms=list(case.get("terms") or []),
                    min_matches=int(case.get("min_matches") or 1),
                )
                row[mode] = matched
                if mode == "vector" and matched["hit"]:
                    vector_hits += 1
                if mode == "routed" and matched["hit"]:
                    routed_hits += 1
            except Exception as e:
                message = f"{case['name']}:{mode}:{type(e).__name__}"
                errors.append(message)
                row[mode] = {"hit": False, "error": str(e)[:160], "route": mode}
        cases.append(row)

    case_count = len(CANARY_EVAL_CASES)
    vector_score = round((vector_hits / case_count) * 100, 1) if case_count else 0.0
    routed_score = round((routed_hits / case_count) * 100, 1) if case_count else 0.0
    point = {
        "label": time.strftime("%H:%M", time.localtime()),
        "vector": vector_score,
        "routed": routed_score,
    }
    _EVAL_HISTORY.append(point)
    del _EVAL_HISTORY[:-10]

    return {
        "status": "partial" if errors else "ok",
        "generated_at": _monit_timestamp(time.time()),
        "ttl_seconds": EVAL_TTL_SECONDS,
        "cases": cases,
        "summary": {
            "case_count": case_count,
            "vector_hits": vector_hits,
            "routed_hits": routed_hits,
            "vector_score": vector_score,
            "routed_score": routed_score,
            "elapsed_s": round(time.time() - started, 3),
            "errors": errors,
        },
        "series": {
            "labels": [item["label"] for item in _EVAL_HISTORY],
            "vector": [item["vector"] for item in _EVAL_HISTORY],
            "routed": [item["routed"] for item in _EVAL_HISTORY],
        },
    }


def _cached_canary_eval(user_id: str, refresh: bool = False) -> Dict[str, Any]:
    now = time.time()
    cache_key = str(user_id or "")
    cached = _EVAL_CACHE.get("data")
    if (
        not refresh
        and cached
        and _EVAL_CACHE.get("user_id") == cache_key
        and now - float(_EVAL_CACHE.get("ts") or 0) < EVAL_TTL_SECONDS
    ):
        return cached

    data = _run_canary_eval(cache_key)
    _EVAL_CACHE.update({"ts": now, "user_id": cache_key, "data": data})
    return data


def _qdrant_delete_points(point_ids: List[str]) -> dict:
    qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
    resp = httpx.post(
        f"{qdrant_url}/collections/{COLLECTION}/points/delete?wait=true",
        json={"points": point_ids},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _qdrant_set_payload(point_ids: List[str], payload: Dict[str, Any]) -> dict:
    if not point_ids or not payload:
        return {"status": "skipped"}
    qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
    resp = httpx.post(
        f"{qdrant_url}/collections/{COLLECTION}/points/payload?wait=true",
        json={"points": point_ids, "payload": payload},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _qdrant_get_points(point_ids: List[str]) -> List[Dict[str, Any]]:
    if not point_ids:
        return []
    qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
    resp = httpx.post(
        f"{qdrant_url}/collections/{COLLECTION}/points",
        json={"ids": point_ids, "with_payload": True, "with_vector": False},
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json().get("result", [])


def _mark_search_access(result: Dict[str, Any]) -> None:
    ids = [str(item.get("id")) for item in result.get("results", []) if item.get("id")]
    if not ids:
        return
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
    try:
        for point in _qdrant_get_points(ids[:50]):
            payload = point.get("payload") or {}
            point_id = str(point.get("id"))
            if _is_low_value_hot_memory(_memory_text(payload), payload):
                continue
            access_count = int(payload.get("access_count") or 0) + 1
            _qdrant_set_payload([point_id], {
                "last_accessed": now,
                "access_count": access_count,
            })
    except Exception as exc:
        _write_monit({"event": "access_mark_error", "error": str(exc)[:200]})


def _filter_low_value_written_points(point_ids: List[str]) -> List[Dict[str, Any]]:
    if not point_ids:
        return []
    filtered: List[Dict[str, Any]] = []
    try:
        for point in _qdrant_get_points(point_ids):
            payload = point.get("payload") or {}
            point_id = str(point.get("id"))
            text = _memory_text(payload)
            if _is_low_value_write_memory(text):
                _qdrant_delete_points([point_id])
                filtered.append({"id": point_id, "text": text[:160]})
    except Exception as exc:
        _write_monit({"event": "write_filter_error", "error": str(exc)[:200]})
    return filtered


def _commit_memory_messages(
    messages: List[Dict[str, str]],
    user_id: str,
    agent_id: Optional[str],
    run_id: Optional[str],
    metadata: Dict[str, Any],
    infer: bool,
    memory_type: Optional[str],
) -> Dict[str, Any]:
    sdk_memory_type = memory_type if memory_type == "procedural_memory" else None
    result = memory.add(
        messages=messages,
        user_id=user_id,
        agent_id=agent_id or metadata.get("agent_id"),
        run_id=run_id or metadata.get("run_id"),
        metadata=metadata or None,
        infer=infer,
        memory_type=sdk_memory_type,
    )
    written_ids = [str(item.get("id")) for item in result.get("results", []) if item.get("id")]
    enrich_payload = {
        key: value
        for key, value in metadata.items()
        if isinstance(value, (str, int, float, bool))
    }
    if metadata:
        enrich_payload["metadata"] = metadata
    if written_ids and enrich_payload:
        _qdrant_set_payload(written_ids, enrich_payload)
    filtered_written = _filter_low_value_written_points(written_ids)
    if filtered_written and isinstance(result, dict):
        original_results = result.get("results")
        if isinstance(original_results, list):
            filtered_ids = {item["id"] for item in filtered_written}
            result["results"] = [
                item for item in original_results
                if str(item.get("id")) not in filtered_ids
            ]
        result["filtered_low_value"] = filtered_written
    return {"result": result, "written_ids": written_ids, "filtered_written": filtered_written}


def _dedup_candidate(user_id: str, text: str, threshold: float = 0.90) -> Optional[Dict[str, Any]]:
    try:
        result = memory.search(text, user_id=user_id, limit=1, rerank=False)
        items = result.get("results", []) if isinstance(result, dict) else []
        if not items:
            return None
        top = items[0]
        score = float(top.get("score", 0) or 0)
        if score >= threshold:
            return {"id": str(top.get("id") or ""), "score": round(score, 4), "memory": _result_text(top)[:160]}
    except Exception as exc:
        _write_monit({"event": "ingest_dedup_error", "error": str(exc)[:200]})
    return None


def _score_distribution(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    buckets = [0, 0, 0, 0, 0, 0]
    top_scores: List[float] = []
    for entry in entries:
        if entry.get("event") != "search_ok":
            continue
        scores = entry.get("scores") or []
        if scores:
            try:
                top_scores.append(float(scores[0]))
            except (TypeError, ValueError):
                pass
        for raw_score in scores:
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if score >= 0.8:
                buckets[5] += 1
            elif score >= 0.7:
                buckets[4] += 1
            elif score >= 0.6:
                buckets[3] += 1
            elif score >= 0.5:
                buckets[2] += 1
            elif score >= 0.3:
                buckets[1] += 1
            else:
                buckets[0] += 1
    return {
        "buckets": buckets,
        "samples": sum(buckets),
        "avg_top_score": round(sum(top_scores) / len(top_scores), 3) if top_scores else None,
    }


def _latency_series(entries: List[Dict[str, Any]], event_name: str, points: int = 15) -> Dict[str, Any]:
    values = [float(e.get("elapsed", 0) or 0) for e in entries if e.get("event") == event_name]
    values = values[-points:]
    labels = [str(i + 1) for i in range(len(values))]
    if not values:
        return {"labels": [], "p50": [], "p95": [], "max": []}
    rolling_p50, rolling_p95, rolling_max = [], [], []
    for index in range(len(values)):
        window = sorted(values[max(0, index - 4):index + 1])
        p50_idx = int((len(window) - 1) * 0.50)
        p95_idx = int((len(window) - 1) * 0.95)
        rolling_p50.append(round(window[p50_idx], 3))
        rolling_p95.append(round(window[p95_idx], 3))
        rolling_max.append(round(max(window), 3))
    return {"labels": labels, "p50": rolling_p50, "p95": rolling_p95, "max": rolling_max}


def _route_breakdown(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    requested = collections.Counter()
    actual = collections.Counter()
    for entry in entries:
        if entry.get("event") not in {"search_ok", "search_fallback_ok"}:
            continue
        requested[entry.get("search_mode") or "vector"] += 1
        actual[entry.get("route") or "vector"] += 1
    return {
        "requested": dict(requested),
        "actual": {
            "vector": int(actual.get("vector", 0)),
            "hybrid": int(actual.get("hybrid", 0)),
        },
    }


def _qdrant_dashboard_summary(user_id: Optional[str] = None) -> Dict[str, Any]:
    qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
    collection_resp = httpx.get(f"{qdrant_url}/collections/{COLLECTION}", timeout=10.0)
    collection_resp.raise_for_status()
    collection = collection_resp.json().get("result", {})

    points: List[Dict[str, Any]] = []
    offset = None
    while True:
        body: Dict[str, Any] = {
            "limit": 256,
            "with_payload": True,
            "with_vector": False,
        }
        if user_id:
            body["filter"] = {"must": [{"key": "user_id", "match": {"value": user_id}}]}
        if offset is not None:
            body["offset"] = offset
        resp = httpx.post(
            f"{qdrant_url}/collections/{COLLECTION}/points/scroll",
            json=body,
            timeout=10.0,
        )
        resp.raise_for_status()
        result = resp.json().get("result", {})
        batch = result.get("points", [])
        points.extend(batch)
        offset = result.get("next_page_offset")
        if offset is None or not batch:
            break

    type_counts = collections.Counter()
    agent_counts = collections.Counter()
    status_counts = collections.Counter()
    active = 0
    short = 0
    filtered_hot = 0
    hot: List[Dict[str, Any]] = []
    for point in points:
        payload = point.get("payload") or {}
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        text = _memory_text(payload)
        memory_type = payload.get("memory_type") or metadata.get("memory_type") or "unknown"
        agent_id = payload.get("agent_id") or payload.get("actor_id") or metadata.get("agent_id") or "unknown"
        status = payload.get("status") or metadata.get("status") or "unknown"
        access_count = int(payload.get("access_count") or 0)
        last_accessed = payload.get("last_accessed") or ""

        type_counts[memory_type] += 1
        agent_counts[agent_id] += 1
        status_counts[status] += 1
        if access_count > 0 or last_accessed:
            active += 1
            if _is_low_value_hot_memory(text, payload):
                filtered_hot += 1
            else:
                hot.append({
                    "id": str(point.get("id")),
                    "text": text,
                    "count": access_count,
                    "last_accessed": last_accessed,
                    "agent": agent_id,
                    "memory_type": memory_type,
                    "status": status,
                })
        if len(text.strip()) < 15:
            short += 1

    hot.sort(key=lambda item: (item["count"], item["last_accessed"]), reverse=True)
    total = len(points)
    access_coverage = round((active / total) * 100, 2) if total else 0
    tracking_mature = access_coverage >= 50.0
    unknown_access = max(0, total - active)
    return {
        "collection": {
            "name": COLLECTION,
            "status": collection.get("status"),
            "points_count": collection.get("points_count", total),
            "segments_count": collection.get("segments_count"),
            "optimizer_status": collection.get("optimizer_status"),
        },
        "total_points": total,
        "dead_rate": {
            "metric_status": "ok" if tracking_mature else "insufficient_tracking",
            "active": active,
            "dead": unknown_access,
            "tracked_points": active,
            "untracked_points": unknown_access,
            "total_points": total,
            "dead_ratio": round((unknown_access / total) * 100, 2) if total and tracking_mature else None,
            "access_metadata_coverage": access_coverage,
            "tracking_available": active > 0,
            "tracking_mature": tracking_mature,
            "min_coverage_for_dead_rate": 50.0,
        },
        "hot_memories": hot[:10],
        "hot_memory_filtered_count": filtered_hot,
        "memory_types": dict(type_counts),
        "agents": dict(agent_counts),
        "statuses": dict(status_counts),
        "fragment_rate": round((short / total) * 100, 2) if total else 0,
        "short_memories": short,
    }


JOURNAL_LOW_SIGNAL_RE = re.compile(r"^(可以|继续|试试|下一步|好的?|行|嗯|ok|go|yes)[，。！？,.!?\s]*$", re.IGNORECASE)
JOURNAL_PROCESS_NOISE_RE = re.compile(
    r"^(用户|助手|助理).{0,30}(同意|选择|询问|建议|提醒|表示|确认|取消|让)|"
    r"(Nothing to save|无需保存|不用保存|已完成|处理完成|继续处理|进入下一步|烟测|smoke)",
    re.IGNORECASE,
)
JOURNAL_TRANSIENT_RE = re.compile(
    r"^(今天|明天|昨天|当前|暂时|刚才|刚刚|这次|下一步)|"
    r"(当前状态|还剩|额度|作废|未决定|待确认|可能|似乎|大概|先不|无需立即|临时)",
    re.IGNORECASE,
)
JOURNAL_IMPLEMENTATION_RE = re.compile(
    r"(server\.py|docker|systemd|Qdrant|Mem0|mem0|Hermes|Codex|sing-box|"
    r"KixDNS|DoH|DNS|payload|metadata|embedding|hybrid|eval|journal|buffer|"
    r"/opt/|/srv/|C:\\|E:\\|10\.0\.0\.10|端口|路径|配置|服务|容器|源码)",
    re.IGNORECASE,
)
JOURNAL_DURABLE_RE = re.compile(
    r"(用户偏好|用户明确|以后|总是|默认|固定为|必须|不要|不再|纠正|稳定|"
    r"长期|复用|规则|决策|结论|事实|应该|倾向于|优先)",
    re.IGNORECASE,
)


def _read_ingest_journal_entries(include_smoke: bool = False, max_entries: int = 2000) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    try:
        files = sorted(
            os.path.join(JOURNAL_DIR, name)
            for name in os.listdir(JOURNAL_DIR)
            if name.endswith(".jsonl")
        )
    except FileNotFoundError:
        return []
    for path in files:
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("event") != "ingest_turn":
                        continue
                    if not include_smoke and _is_journal_smoke(entry):
                        continue
                    entries.append(entry)
        except OSError:
            continue
    entries.sort(key=lambda item: float(item.get("ts") or 0))
    return entries[-max_entries:]


def _is_journal_smoke(entry: Dict[str, Any]) -> bool:
    raw = " ".join(str(entry.get(key) or "") for key in ("user_id", "session_id", "source"))
    return "smoke" in raw.lower()


def _journal_entry_text(entry: Dict[str, Any]) -> str:
    if entry.get("redacted"):
        return ""
    return "\n".join(
        part.strip()
        for part in (entry.get("user_content") or "", entry.get("assistant_content") or "")
        if part and part.strip()
    )


def _journal_unit_counts(entries: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = collections.Counter()
    for entry in entries:
        result_counts = entry.get("result_counts") or {}
        counts["journal_committed"] += int(result_counts.get("committed") or 0)
        counts["journal_rejected"] += int(result_counts.get("rejected") or 0)
        counts["journal_noop"] += int(result_counts.get("noop") or 0)
    return dict(counts)


def _classify_journal_text(text: str, redacted: bool = False) -> Dict[str, str]:
    compact = re.sub(r"\s+", "", text or "")
    if redacted or SENSITIVE_MEMORY_RE.search(text or ""):
        return {"label": "sensitive_or_unsafe", "decision": "no", "reason": "sensitive_or_redacted"}
    if not compact:
        return {"label": "empty_or_redacted", "decision": "no", "reason": "empty"}
    if JOURNAL_LOW_SIGNAL_RE.search(compact) or JOURNAL_PROCESS_NOISE_RE.search(text):
        return {"label": "process_noise", "decision": "no", "reason": "process_or_low_signal"}
    if JOURNAL_TRANSIENT_RE.search(text):
        return {"label": "transient_state", "decision": "no", "reason": "temporal_or_uncertain"}
    if JOURNAL_IMPLEMENTATION_RE.search(text) and (JOURNAL_DURABLE_RE.search(text) or len(compact) >= 24):
        return {"label": "implementation_note", "decision": "yes", "reason": "technical_reusable"}
    if JOURNAL_DURABLE_RE.search(text):
        return {"label": "durable_fact", "decision": "yes", "reason": "durable_pattern"}
    if len(compact) < 18:
        return {"label": "fragment", "decision": "review", "reason": "too_short_for_confidence"}
    return {"label": "needs_human_review", "decision": "review", "reason": "no_strong_heuristic"}


def _journal_old_units(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    units: List[Dict[str, Any]] = []
    for idx, entry in enumerate(entries, 1):
        text = _journal_entry_text(entry)
        counts = _journal_unit_counts([entry])
        units.append({
            "mode": "old_per_turn",
            "unit_id": f"old-{idx:05d}",
            "session_id": str(entry.get("session_id") or ""),
            "agent_id": str(entry.get("agent_id") or ""),
            "source": str(entry.get("source") or ""),
            "boundary_reason": "per_turn",
            "entry_count": 1,
            "text": text,
            "redacted": bool(entry.get("redacted")),
            **counts,
        })
    return units


def _journal_new_units(entries: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], int]:
    units: List[Dict[str, Any]] = []
    by_session: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    for entry in entries:
        session_id = str(entry.get("session_id") or entry.get("run_id") or "default")
        by_session[session_id].append(entry)
    pending_buffers = 0
    unit_index = 0

    def append_unit(session_id: str, reason: str, unit_entries: List[Dict[str, Any]], outcome_entries: List[Dict[str, Any]]) -> None:
        nonlocal unit_index
        unit_index += 1
        text = "\n".join(_journal_entry_text(item) for item in unit_entries if _journal_entry_text(item))
        counts = _journal_unit_counts(outcome_entries)
        first = unit_entries[0] if unit_entries else {}
        units.append({
            "mode": "new_boundary",
            "unit_id": f"new-{unit_index:05d}",
            "session_id": session_id,
            "agent_id": str(first.get("agent_id") or ""),
            "source": str(first.get("source") or ""),
            "boundary_reason": reason,
            "entry_count": len(unit_entries),
            "text": text,
            "redacted": any(bool(item.get("redacted")) for item in unit_entries),
            **counts,
        })

    for session_id, session_entries in by_session.items():
        buffer: List[Dict[str, Any]] = []
        for entry in session_entries:
            boundary = entry.get("boundary") or {}
            reason = str(boundary.get("reason") or "")
            reached = bool(boundary.get("reached"))
            if entry.get("redacted") or reason in {"sensitive_turn", "system_garbage"}:
                append_unit(session_id, reason or "rejected", [entry], [entry])
                continue
            if reached and reason == "topic_shift":
                if buffer:
                    append_unit(session_id, "topic_shift", list(buffer), [entry])
                buffer = [entry]
                continue
            buffer.append(entry)
            if reached:
                append_unit(session_id, reason or "boundary", list(buffer), [entry])
                buffer = []
        if buffer:
            pending_buffers += 1
    return units, pending_buffers


def _journal_unit_row(unit: Dict[str, Any]) -> Dict[str, Any]:
    cls = _classify_journal_text(unit.get("text", ""), bool(unit.get("redacted")))
    excerpt = re.sub(r"\s+", " ", unit.get("text", "")).strip()[:240]
    return {
        **{key: value for key, value in unit.items() if key != "text"},
        "auto_label": cls["label"],
        "auto_decision": cls["decision"],
        "auto_reason": cls["reason"],
        "text_excerpt": excerpt,
    }


def _journal_mode_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    label_counts = collections.Counter(row.get("auto_label") for row in rows)
    decision_counts = collections.Counter(row.get("auto_decision") for row in rows)
    return {
        "units": len(rows),
        "labels": dict(label_counts),
        "decisions": dict(decision_counts),
        "journal_committed": sum(int(row.get("journal_committed") or 0) for row in rows),
        "journal_rejected": sum(int(row.get("journal_rejected") or 0) for row in rows),
        "journal_noop": sum(int(row.get("journal_noop") or 0) for row in rows),
    }


def _journal_replay_report(include_smoke: bool = False, max_entries: int = 2000, sample_limit: int = 24) -> Dict[str, Any]:
    entries = _read_ingest_journal_entries(include_smoke=include_smoke, max_entries=max_entries)
    old_rows = [_journal_unit_row(unit) for unit in _journal_old_units(entries)]
    new_units, pending_buffers = _journal_new_units(entries)
    new_rows = [_journal_unit_row(unit) for unit in new_units]
    old_summary = _journal_mode_summary(old_rows)
    new_summary = _journal_mode_summary(new_rows)
    old_units = old_summary["units"] or 1
    new_units_count = new_summary["units"] or 1
    human_seed = sorted(
        old_rows + new_rows,
        key=lambda row: (
            row.get("auto_decision") != "review",
            row.get("auto_label") not in {"process_noise", "transient_state", "durable_fact", "implementation_note"},
            row.get("mode"),
            row.get("unit_id"),
        ),
    )[:sample_limit]
    old_noise = old_summary["labels"].get("process_noise", 0) + old_summary["labels"].get("transient_state", 0)
    new_noise = new_summary["labels"].get("process_noise", 0) + new_summary["labels"].get("transient_state", 0)
    return {
        "status": "ok",
        "generated_at": _monit_timestamp(time.time()),
        "include_smoke": include_smoke,
        "journal_dir": JOURNAL_DIR,
        "journal_entries": len(entries),
        "sessions": len({entry.get("session_id") for entry in entries}),
        "agents": dict(collections.Counter(str(entry.get("agent_id") or "unknown") for entry in entries)),
        "sources": dict(collections.Counter(str(entry.get("source") or "unknown") for entry in entries)),
        "boundary_reasons": dict(collections.Counter(str((entry.get("boundary") or {}).get("reason") or "none") for entry in entries)),
        "old_per_turn": old_summary,
        "new_boundary": new_summary,
        "pending_buffers": pending_buffers,
        "unit_reduction_pct": round((1 - (new_summary["units"] / old_units)) * 100, 2),
        "old_noise_pct": round((old_noise / old_units) * 100, 2),
        "new_noise_pct": round((new_noise / new_units_count) * 100, 2),
        "insufficient_real_data": (not include_smoke and len(entries) < 20),
        "human_label_seed": human_seed,
    }


@app.post("/v1/memories/ingest-turn")
async def ingest_turn(r: IngestTurnReq):
    t0 = time.time()
    agent_id = r.agent_id or "hermes"
    run_id = r.run_id or r.session_id
    session_key = r.session_id or r.run_id or "default"
    source = r.source or "hermes-sync-turn"
    user_content = (r.user_content or "").strip()
    assistant_content = (r.assistant_content or "").strip()
    committed: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    review: List[Dict[str, Any]] = []
    noop: List[Dict[str, Any]] = []
    boundary: Dict[str, Any] = {
        "enabled": SESSION_BUFFER_ENABLED,
        "reached": not SESSION_BUFFER_ENABLED,
        "reason": "disabled" if not SESSION_BUFFER_ENABLED else None,
        "turn_count": 0,
        "extract_scope": "turn" if not SESSION_BUFFER_ENABLED else "buffer",
    }

    def _result_payload() -> Dict[str, Any]:
        return {
            "committed": committed,
            "rejected": rejected,
            "review": review,
            "noop": noop,
            "boundary": boundary,
        }

    def _finish(reason: Optional[str] = None, *, redacted: bool = False) -> Dict[str, Any]:
        elapsed = round(time.time() - t0, 3)
        if reason and not boundary.get("reason"):
            boundary["reason"] = reason
        _write_monit({"event": "ingest_turn", "agent_id": agent_id, "elapsed": elapsed,
                       "candidate_count": boundary.get("candidate_count", 0),
                       "committed": len(committed),
                       "rejected": len(rejected),
                       "review": len(review),
                       "noop": len(noop),
                       "reason": reason,
                       "boundary_reached": boundary.get("reached"),
                       "boundary_reason": boundary.get("reason"),
                       "buffer_turns": boundary.get("turn_count"),
                       "extract_scope": boundary.get("extract_scope")})
        payload = _result_payload()
        _write_ingest_journal(user_id=r.user_id, agent_id=agent_id, session_id=session_key,
                              run_id=run_id, source=source, user_content=user_content,
                              assistant_content=assistant_content, result=payload,
                              boundary=boundary, elapsed=elapsed, redacted=redacted)
        return payload

    try:
        if SENSITIVE_MEMORY_RE.search(f"{user_content}\n{assistant_content}"):
            rejected.append({"reason": "sensitive_turn"})
            boundary.update({"reached": False, "reason": "sensitive_turn", "extract_scope": "none"})
            return _finish("sensitive_turn", redacted=True)

        if _is_ingest_garbage_turn(user_content, assistant_content):
            rejected.append({"reason": "system_garbage"})
            boundary.update({"reached": False, "reason": "system_garbage", "extract_scope": "none"})
            return _finish("system_garbage")

        compact_user = re.sub(r"\s+", "", user_content)
        extract_messages = [
            {"role": "user", "content": user_content},
            {"role": "assistant", "content": assistant_content},
        ]
        buffer_path = None

        if SESSION_BUFFER_ENABLED:
            existing_path = _session_buffer_path(r.user_id, agent_id, session_key)
            existing_buffer = _load_session_buffer(existing_path)
            existing_turns = existing_buffer.get("turns") or []
            topic_shift = _is_session_topic_shift(existing_turns, user_content, assistant_content)

            if topic_shift:
                buffer_path = existing_path
                turns = existing_turns
                boundary.update({
                    "reached": True,
                    "reason": "topic_shift",
                    "turn_count": len(turns),
                    "extract_scope": "buffer",
                    "next_buffer_started": True,
                })
                extract_messages = [{"role": "user", "content": _render_session_buffer_for_extraction(turns)}]
            else:
                buffer = _append_session_turn(
                    user_id=r.user_id,
                    agent_id=agent_id,
                    session_key=session_key,
                    user_content=user_content,
                    assistant_content=assistant_content,
                    source=source,
                )
                turns = buffer.get("turns") or []
                buffer_path = buffer.get("path")
                reason = _session_boundary_reason(buffer, user_content, assistant_content)
                boundary.update({
                    "reached": bool(reason),
                    "reason": reason,
                    "turn_count": len(turns),
                    "low_signal_turn": _is_low_signal_boundary_turn(user_content),
                    "extract_scope": "buffer" if reason else "none",
                })
                if not reason:
                    noop.append({"reason": "buffered"})
                    if boundary.get("low_signal_turn"):
                        noop.append({"reason": "low_signal_turn"})
                    if len(compact_user) < 10:
                        noop.append({"reason": "short_user"})
                    return _finish("buffered")
                extract_messages = [{"role": "user", "content": _render_session_buffer_for_extraction(turns)}]
        elif len(compact_user) < 10:
            noop.append({"reason": "short_user"})
            boundary.update({"reached": False, "reason": "short_user", "extract_scope": "none"})
            return _finish("short_user")

        candidates = extract_facts_from_messages(extract_messages, r.user_id)
        boundary["candidate_count"] = len(candidates)

        seen_candidates = set()
        for idx, raw_candidate in enumerate(candidates):
            text = re.sub(r"\s+", " ", str(raw_candidate or "").strip())
            if not text or text in seen_candidates:
                continue
            seen_candidates.add(text)

            rejection_reason = _candidate_rejection_reason(text)
            if rejection_reason:
                rejected.append({"candidate": text[:240], "reason": rejection_reason})
                continue

            memory_type = _classify_ingest_candidate(text)
            if memory_type == "manual_review":
                review.append({"candidate": text[:240], "reason": "review_pattern"})
                continue

            duplicate = _dedup_candidate(r.user_id, text)
            if duplicate:
                noop.append({"candidate": text[:240], "reason": "duplicate", "match": duplicate})
                continue

            metadata = dict(r.metadata or {})
            metadata.update({
                "agent_id": agent_id,
                "actor_id": agent_id,
                "source": source,
                "writer": "ingest-turn",
                "status": "active",
                "memory_type": memory_type,
                "schema_version": "mem0-server-ingest-v1",
                "verified_at": time.strftime("%Y-%m-%d"),
                "ingest_candidate_index": idx,
                "ingest_scope": boundary.get("extract_scope"),
                "ingest_boundary_reason": boundary.get("reason"),
                "ingest_buffer_turns": boundary.get("turn_count"),
            })
            if run_id:
                metadata["run_id"] = run_id
                metadata["session_id"] = run_id

            commit = _commit_memory_messages(
                messages=[{"role": "user", "content": text}],
                user_id=r.user_id,
                agent_id=agent_id,
                run_id=run_id,
                metadata=metadata,
                infer=False,
                memory_type=memory_type,
            )
            result = commit["result"]
            filtered_written = commit["filtered_written"]
            if filtered_written:
                rejected.append({"candidate": text[:240], "reason": "post_write_filter",
                                 "filtered": filtered_written})
                continue
            committed.extend([
                {
                    "id": str(item.get("id")),
                    "memory": item.get("memory") or text,
                    "memory_type": memory_type,
                }
                for item in result.get("results", [])
                if item.get("id")
            ])

        if not candidates:
            noop.append({"reason": "no_candidates"})
        elif not committed and not rejected and not review and not noop:
            noop.append({"reason": "empty_after_normalization"})

        if buffer_path and boundary.get("reached"):
            _clear_session_buffer(buffer_path)
            if boundary.get("next_buffer_started"):
                next_buffer = _append_session_turn(
                    user_id=r.user_id,
                    agent_id=agent_id,
                    session_key=session_key,
                    user_content=user_content,
                    assistant_content=assistant_content,
                    source=source,
                )
                boundary["next_buffer_turn_count"] = len(next_buffer.get("turns") or [])

        elapsed = round(time.time() - t0, 3)
        _write_monit({"event": "ingest_turn", "agent_id": agent_id, "elapsed": elapsed,
                       "candidate_count": len(candidates),
                       "committed": len(committed),
                       "rejected": len(rejected),
                       "review": len(review),
                       "noop": len(noop),
                       "boundary_reached": boundary.get("reached"),
                       "boundary_reason": boundary.get("reason"),
                       "buffer_turns": boundary.get("turn_count"),
                       "extract_scope": boundary.get("extract_scope")})
        if committed or rejected or review:
            _write_monit({"event": "ingest_candidates", "agent_id": agent_id,
                           "committed": len(committed),
                           "rejected": len(rejected),
                           "review": len(review),
                           "committed_samples": [item.get("memory", "")[:120] for item in committed[:5]],
                           "rejected_reasons": [item.get("reason") for item in rejected[:10]],
                           "review_samples": [item.get("candidate", "")[:120] for item in review[:5]]})
        if committed:
            _write_monit({"event": "add", "elapsed": elapsed, "written": len(committed),
                           "filtered": len([item for item in rejected if item.get("reason") == "post_write_filter"]),
                           "msg_count": boundary.get("turn_count") or 2,
                           "agent_id": agent_id, "source": "ingest-turn"})
        payload = _result_payload()
        _write_ingest_journal(user_id=r.user_id, agent_id=agent_id, session_id=session_key,
                              run_id=run_id, source=source, user_content=user_content,
                              assistant_content=assistant_content, result=payload,
                              boundary=boundary, elapsed=elapsed)
        return payload
    except Exception as e:
        elapsed = round(time.time() - t0, 3)
        _write_monit({"event": "ingest_error", "elapsed": elapsed,
                       "agent_id": agent_id, "error": str(e)[:200]})
        try:
            _write_ingest_journal(user_id=r.user_id, agent_id=agent_id, session_id=session_key,
                                  run_id=run_id, source=source, user_content=user_content,
                                  assistant_content=assistant_content, result=_result_payload(),
                                  boundary=boundary, elapsed=elapsed, error=str(e))
        except Exception:
            pass
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/v1/memories/")
async def add(r: AddReq):
    t0 = time.time()
    try:
        _validate_add_request(r)
        msg_dicts = [{"role": m.role, "content": m.content} for m in r.messages]
        metadata = _metadata_for_add(r)
        commit = _commit_memory_messages(
            messages=msg_dicts,
            user_id=r.user_id,
            agent_id=r.agent_id or metadata.get("agent_id"),
            run_id=r.run_id or metadata.get("run_id"),
            metadata=metadata,
            infer=r.infer,
            memory_type=r.memory_type,
        )
        elapsed = round(time.time() - t0, 3)
        result = commit["result"]
        written = len(result.get("results", []))
        filtered_written = commit["filtered_written"]
        _write_monit({"event": "add", "elapsed": elapsed, "written": written,
                       "filtered": len(filtered_written),
                       "msg_count": len(r.messages),
                       "agent_id": r.agent_id or metadata.get("agent_id", "")})
        if filtered_written:
            _write_monit({"event": "add_filtered", "filtered": len(filtered_written),
                           "ids": [item["id"] for item in filtered_written[:20]],
                           "samples": [item["text"] for item in filtered_written[:5]]})
        return result
    except HTTPException:
        raise
    except Exception as e:
        _write_monit({"event": "add_error", "elapsed": round(time.time() - t0, 3),
                       "error": str(e)[:200]})
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/v1/memories/search/")
async def search(r: SearchReq):
    """Search with timeout protection + Aliyun embedding fallback + monit."""
    t0 = time.time()
    loop = asyncio.get_event_loop()
    top_k = max(1, min(int(r.top_k or 10), 50))
    fetch_k = max(top_k, min(int(r.fetch_k or top_k * 4), 200))
    try:
        result = await asyncio.wait_for(
            loop.run_in_executor(
                _embed_executor,
                lambda: memory.search(
                    r.query,
                    user_id=r.user_id,
                    agent_id=r.agent_id,
                    run_id=r.run_id,
                    limit=fetch_k,
                    filters=r.filters,
                    threshold=r.threshold,
                    rerank=bool(r.rerank),
                )
            ),
            timeout=25.0
        )
        result = _routed_hybrid_result(result, r, top_k, fetch_k)
        _mark_search_access(result)
        elapsed = round(time.time() - t0, 3)
        n = len(result.get("results", []))
        scores = [
            round(float(item.get("score", 0) or 0), 4)
            for item in result.get("results", [])[:top_k]
        ]
        _write_monit({"event": "search_ok", "elapsed": elapsed, "results": n,
                       "fallback": False, "query_len": len(r.query),
                       "scores": scores,
                       "top_k": top_k, "fetch_k": fetch_k,
                       "search_mode": (r.search_mode or "vector"),
                       "route": result.get("route", "vector"),
                       "filtered": bool(r.filters or r.agent_id or r.run_id)})
        return result
    except (asyncio.TimeoutError, Exception) as e:
        is_timeout = isinstance(e, asyncio.TimeoutError)
        kind = "timeout" if is_timeout else str(type(e).__name__)
        _write_monit({"event": "search_primary_fail", "elapsed": round(time.time() - t0, 3),
                       "primary_error": kind})
        print(f"[Search] Primary embedding {kind}, trying Aliyun fallback...", file=sys.stderr)

        try:
            vec = await asyncio.wait_for(
                loop.run_in_executor(_fallback_executor, lambda: _aliyun_embed(r.query)),
                timeout=15.0
            )
            result = await asyncio.wait_for(
                loop.run_in_executor(
                    _embed_executor,
                    lambda: _search_qdrant_with_vector(
                        vec,
                        r.user_id,
                        fetch_k,
                        filters=r.filters,
                        threshold=r.threshold,
                        agent_id=r.agent_id,
                        run_id=r.run_id,
                    )
                ),
                timeout=10.0
            )
            result = _routed_hybrid_result(result, r, top_k, fetch_k)
            _mark_search_access(result)
            elapsed = round(time.time() - t0, 3)
            n = len(result.get("results", []))
            scores = [
                round(float(item.get("score", 0) or 0), 4)
                for item in result.get("results", [])[:top_k]
            ]
            _write_monit({"event": "search_fallback_ok", "elapsed": elapsed, "results": n,
                           "fallback": True, "primary_error": kind,
                           "scores": scores,
                           "search_mode": (r.search_mode or "vector"),
                           "route": result.get("route", "vector")})
            return result
        except Exception as e2:
            elapsed = round(time.time() - t0, 3)
            _write_monit({"event": "search_fallback_fail", "elapsed": elapsed,
                           "fallback": True, "primary_error": kind,
                           "fallback_error": str(e2)[:200]})
            return {"results": [], "error": f"primary {kind}, fallback failed"}


@app.post("/v1/memories/rebuild/")
async def rebuild(r: RebuildReq):
    try:
        msg_dicts = [{"role": m.role, "content": m.content} for m in r.messages]
        facts = extract_facts_from_messages(msg_dicts, r.user_id)
        return {"facts": facts, "raw_messages": msg_dicts}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(
            status_code=200,
            content={"facts": [], "error": str(e)}
        )


@app.delete("/v1/memories/{memory_id}")
async def delete_memory(memory_id: str):
    try:
        result = _qdrant_delete_points([memory_id])
        return {
            "deleted": memory_id,
            "status": "ok",
            "method": "qdrant_point_delete",
            "qdrant": result,
        }
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/v1/memories/")
async def delete_user_memories(user_id: str):
    # Intentionally disabled. A previous Mem0 SDK delete_all() path dropped the
    # entire Qdrant collection. Bulk deletion should be done offline with a
    # fresh snapshot and an explicit reviewed ID list.
    raise HTTPException(
        status_code=403,
        detail="bulk user deletion is disabled; delete reviewed memory IDs individually",
    )


# --- Monit endpoint ---

@app.get("/v1/memories/monit")
async def get_monit():
    """Return aggregated monit metrics from monit log file."""
    try:
        entries = _read_monit_entries()
        if not entries:
            return {"status": "no_data", "note": f"monit log not found or empty at {MONIT_FILE}"}
        now = time.time()

        def window_stats(seconds: int) -> dict:
            subset = [e for e in entries if now - float(e.get("_ts", 0) or 0) <= seconds]
            return _monit_stats(subset)

        return {
            "status": "ok",
            **_monit_stats(entries),
            "recent_1h": window_stats(3600),
            "recent_24h": window_stats(86400),
        }
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@app.get("/api/monit/tail")
async def get_monit_tail(lines: int = Query(default=200, ge=1, le=1000)):
    """Return recent monit JSONL entries for the dashboard event table."""
    try:
        entries = _read_monit_entries()
        return entries[-lines:]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/monit/qdrant/collection")
async def get_monit_qdrant_collection():
    """Return Qdrant collection metadata through the Mem0 API origin."""
    try:
        qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
        resp = httpx.get(
            f"{qdrant_url}/collections/{COLLECTION}",
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/monit/dashboard")
async def get_monit_dashboard(
    user_id: Optional[str] = Query(default=os.getenv("MEM0_USER_ID", "631288870184681503")),
    lines: int = Query(default=500, ge=50, le=2000),
):
    """Return a read-only dashboard snapshot built from monit JSONL and full Qdrant payload scroll."""
    try:
        entries = _read_monit_entries()[-lines:]
        return {
            "status": "ok",
            "generated_at": _monit_timestamp(time.time()),
            "monit": {
                **_monit_stats(entries),
                "score_distribution": _score_distribution(entries),
                "route_breakdown": _route_breakdown(entries),
                "write_funnel": _write_funnel(entries),
                "ingest_funnel": _ingest_funnel(entries),
                "write_latency": _latency_series(entries, "add"),
                "search_latency": _latency_series(entries, "search_ok"),
                "events_considered": len(entries),
            },
            "qdrant": _qdrant_dashboard_summary(user_id),
            "eval": _cached_canary_eval(user_id or ""),
            "journal_replay": _journal_replay_report(include_smoke=False, max_entries=2000, sample_limit=12),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/monit/journal-replay")
async def get_monit_journal_replay(
    include_smoke: bool = Query(default=False),
    max_entries: int = Query(default=2000, ge=1, le=10000),
    sample_limit: int = Query(default=24, ge=0, le=200),
):
    """Return a read-only old-per-turn vs new-boundary replay comparison from raw session journal."""
    try:
        return _journal_replay_report(
            include_smoke=include_smoke,
            max_entries=max_entries,
            sample_limit=sample_limit,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/monit/eval")
async def get_monit_eval(
    user_id: Optional[str] = Query(default=os.getenv("MEM0_USER_ID", "631288870184681503")),
    refresh: bool = Query(default=False),
):
    """Return the read-only canary eval baseline used by dashboard panel 0-D."""
    try:
        return _cached_canary_eval(user_id or "", refresh=refresh)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/monit/qdrant/points/scroll")
async def post_monit_qdrant_scroll(body: Optional[Dict[str, Any]] = None):
    """Proxy a safe Qdrant scroll call for the dashboard."""
    try:
        body = dict(body or {})
        limit = max(1, min(int(body.get("limit") or 100), 1000))
        payload = {
            "limit": limit,
            "with_payload": bool(body.get("with_payload", True)),
            "with_vector": False,
        }
        if body.get("offset") is not None:
            payload["offset"] = body.get("offset")
        if isinstance(body.get("filter"), dict):
            payload["filter"] = body["filter"]
        qdrant_url = f"http://{QDRANT_HOST}:{QDRANT_PORT}"
        resp = httpx.post(
            f"{qdrant_url}/collections/{COLLECTION}/points/scroll",
            json=payload,
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
