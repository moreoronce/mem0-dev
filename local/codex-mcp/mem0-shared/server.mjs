#!/usr/bin/env node

const MEM0_HOST = (process.env.MEM0_HOST || "http://10.0.0.10:8000").replace(/\/+$/, "");
const MEM0_USER_ID = process.env.MEM0_USER_ID || "631288870184681503";
const MEM0_AGENT_ID = process.env.MEM0_AGENT_ID || "codex";
const MEM0_COLLECTION = process.env.MEM0_COLLECTION || "memory_qwen3_v2";
const QDRANT_HOST = (process.env.QDRANT_HOST || MEM0_HOST.replace(/:8000$/, ":6333")).replace(/\/+$/, "");

function send(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

function reply(id, result) {
  send({ jsonrpc: "2.0", id, result });
}

function fail(id, code, message) {
  send({ jsonrpc: "2.0", id, error: { code, message } });
}

function textArg(args, name, fallback = "") {
  const value = args?.[name];
  return typeof value === "string" ? value : fallback;
}

function boolArg(args, name, fallback = false) {
  const value = args?.[name];
  return typeof value === "boolean" ? value : fallback;
}

function numArg(args, name, fallback, min = -Infinity, max = Infinity) {
  const value = args?.[name];
  const n = Number.isFinite(value) ? value : fallback;
  return Math.max(min, Math.min(max, n));
}

function objectArg(args, name, fallback = null) {
  const value = args?.[name];
  return value && typeof value === "object" && !Array.isArray(value) ? value : fallback;
}

function assertSafeMemoryText(text) {
  const sensitive = /(api[_-]?key|bearer\s+[a-z0-9._-]+|token|secret|password|passwd|pwd|密码|口令|私钥|密钥)/i;
  if (sensitive.test(text)) {
    throw new Error("Refusing to store memory text that looks like it may contain credentials or secrets.");
  }
  const compact = text.replace(/\s+/g, "");
  if (compact.length < 8) {
    throw new Error("Refusing to store very short memory text; add enough context to make it reusable.");
  }
}

async function postJson(url, body, timeoutMs = 30000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal: ctrl.signal,
    });
    const text = await resp.text();
    let data;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { text };
    }
    if (!resp.ok) throw new Error(`${resp.status} ${resp.statusText}: ${text.slice(0, 800)}`);
    return data;
  } finally {
    clearTimeout(timer);
  }
}

async function getText(url, timeoutMs = 10000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { signal: ctrl.signal });
    const text = await resp.text();
    return { ok: resp.ok, status: resp.status, text: text.slice(0, 300) };
  } catch (err) {
    return { ok: false, status: 0, text: String(err?.message ?? err) };
  } finally {
    clearTimeout(timer);
  }
}

function unwrapSearch(data) {
  const raw = Array.isArray(data?.results) ? data.results : Array.isArray(data) ? data : [];
  return raw.map((r) => ({
    id: String(r?.id ?? ""),
    memory: String(r?.memory ?? r?.data ?? r?.payload?.data ?? ""),
    score: typeof r?.score === "number" ? r.score : undefined,
    created_at: r?.created_at ?? r?.payload?.created_at ?? "",
    updated_at: r?.updated_at ?? r?.payload?.updated_at ?? "",
    user_id: r?.user_id ?? r?.payload?.user_id ?? "",
    metadata: r?.metadata ?? r?.payload?.metadata ?? null,
  })).filter((r) => r.memory);
}

function parseTime(value) {
  const t = Date.parse(String(value || ""));
  return Number.isFinite(t) ? t : 0;
}

function formatMemories(items, { title = "Memories", includeScore = true } = {}) {
  const lines = [`## ${title}`, ""];
  if (!items.length) {
    lines.push("(no memories returned)");
    return lines.join("\n");
  }
  for (const item of items) {
    const score = includeScore && typeof item.score === "number" ? ` score=${item.score.toFixed(3)}` : "";
    const date = item.created_at ? ` created=${item.created_at}` : "";
    const id = item.id ? ` id=${item.id}` : "";
    lines.push(`- ${item.memory}${score}${date}${id}`);
  }
  return lines.join("\n");
}

async function mem0Search(args) {
  const query = textArg(args, "query").trim();
  if (!query) throw new Error("query is required");
  const topK = numArg(args, "top_k", 10, 1, 50);
  const fetchK = numArg(args, "fetch_k", Math.min(topK * 4, 200), topK, 200);
  const rerank = boolArg(args, "rerank", false);
  const filters = objectArg(args, "filters");
  const threshold = args?.threshold === undefined ? undefined : numArg(args, "threshold", undefined, 0, 1);
  const searchMode = textArg(args, "search_mode", "").trim();
  const bm25K = args?.bm25_k === undefined ? undefined : numArg(args, "bm25_k", undefined, topK, 200);
  const hybridAlpha = args?.hybrid_alpha === undefined ? undefined : numArg(args, "hybrid_alpha", undefined, 0, 1);
  const coverageBoost = args?.coverage_boost === undefined ? undefined : numArg(args, "coverage_boost", undefined, 0, 1);
  const data = await postJson(`${MEM0_HOST}/v1/memories/search/`, {
    query,
    user_id: MEM0_USER_ID,
    top_k: topK,
    fetch_k: fetchK,
    rerank,
    ...(filters ? { filters } : {}),
    ...(threshold !== undefined ? { threshold } : {}),
    ...(searchMode ? { search_mode: searchMode } : {}),
    ...(bm25K !== undefined ? { bm25_k: bm25K } : {}),
    ...(hybridAlpha !== undefined ? { hybrid_alpha: hybridAlpha } : {}),
    ...(coverageBoost !== undefined ? { coverage_boost: coverageBoost } : {}),
  });
  return formatMemories(unwrapSearch(data), { title: `Mem0 search: ${query}` });
}

async function mem0SearchRecent(args) {
  const query = textArg(args, "query").trim();
  if (!query) throw new Error("query is required");
  const topK = numArg(args, "top_k", 10, 1, 50);
  const decayDays = numArg(args, "decay_days", 14, 1, 365);
  const semanticWeight = numArg(args, "semantic_weight", 0.7, 0, 1);
  const data = await postJson(`${MEM0_HOST}/v1/memories/search/`, {
    query,
    user_id: MEM0_USER_ID,
    top_k: Math.min(topK * 4, 200),
    fetch_k: Math.min(topK * 8, 200),
    rerank: boolArg(args, "rerank", false),
  });
  const now = Date.now();
  const ranked = unwrapSearch(data).map((item) => {
    const ageDays = parseTime(item.updated_at || item.created_at) ? (now - parseTime(item.updated_at || item.created_at)) / 86400000 : 365;
    const recency = Math.max(0, Math.min(1, Math.pow(0.5, ageDays / decayDays)));
    const semantic = typeof item.score === "number" ? item.score : 0.5;
    return { ...item, score: semantic * semanticWeight + recency * (1 - semanticWeight) };
  }).sort((a, b) => (b.score ?? 0) - (a.score ?? 0)).slice(0, topK);
  return formatMemories(ranked, { title: `Mem0 recent search: ${query}` });
}

async function mem0Conclude(args) {
  const conclusion = textArg(args, "conclusion").trim();
  if (!conclusion) throw new Error("conclusion is required");
  assertSafeMemoryText(conclusion);
  const memoryType = textArg(args, "memory_type", "fact").trim() || "fact";
  const drift = textArg(args, "drift", "").trim();
  const extraMetadata = objectArg(args, "metadata", {});
  const metadata = {
    ...extraMetadata,
    agent_id: MEM0_AGENT_ID,
    actor_id: MEM0_AGENT_ID,
    source: "codex",
    writer: "mem0-shared-mcp",
    memory_type: memoryType,
    status: "active",
    verified_at: new Date().toISOString().slice(0, 10),
    ...(drift ? { drift } : {}),
  };
  const data = await postJson(`${MEM0_HOST}/v1/memories/`, {
    messages: [{ role: "user", content: conclusion }],
    user_id: MEM0_USER_ID,
    agent_id: MEM0_AGENT_ID,
    memory_type: memoryType,
    metadata,
    infer: false,
  }, 20000);
  const items = unwrapSearch(data);
  return [
    "## Mem0 conclude stored",
    "",
    items.length ? formatMemories(items, { title: "Stored", includeScore: false }) : JSON.stringify(data, null, 2),
  ].join("\n");
}

async function scrollQdrant(limit) {
  const data = await postJson(`${QDRANT_HOST}/collections/${MEM0_COLLECTION}/points/scroll`, {
    limit: Math.min(Math.max(limit, 1), 200),
    with_payload: true,
    filter: { must: [{ key: "user_id", match: { value: MEM0_USER_ID } }] },
  }, 20000);
  const points = data?.result?.points ?? [];
  return points.map((p) => ({
    id: String(p?.id ?? ""),
    memory: String(p?.payload?.data ?? p?.payload?.memory ?? ""),
    created_at: p?.payload?.created_at ?? "",
    updated_at: p?.payload?.updated_at ?? "",
    user_id: p?.payload?.user_id ?? "",
  })).filter((p) => p.memory);
}

async function mem0Profile(args) {
  const limit = numArg(args, "limit", 30, 1, 200);
  const items = await scrollQdrant(limit);
  items.sort((a, b) => parseTime(b.updated_at || b.created_at) - parseTime(a.updated_at || a.created_at));
  return formatMemories(items.slice(0, limit), { title: `Mem0 profile sample (${items.length})`, includeScore: false });
}

async function mem0Health() {
  const [mem0, qdrant] = await Promise.all([
    getText(`${MEM0_HOST}/docs`),
    getText(`${QDRANT_HOST}/collections`),
  ]);
  return [
    "## Mem0 Shared Health",
    "",
    `- Mem0 host: ${MEM0_HOST} -> ${mem0.status} ${mem0.ok ? "OK" : mem0.text}`,
    `- Qdrant host: ${QDRANT_HOST} -> ${qdrant.status} ${qdrant.ok ? "OK" : qdrant.text}`,
    `- Collection: ${MEM0_COLLECTION}`,
    `- User ID: ${MEM0_USER_ID}`,
    `- Agent ID for writes: ${MEM0_AGENT_ID}`,
  ].join("\n");
}

const tools = [
  {
    name: "mem0_search",
    description: "Search the shared Hermes/Codex Mem0 memory store by meaning.",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string" },
        top_k: { type: "number", default: 10 },
        fetch_k: { type: "number", default: 40 },
        rerank: { type: "boolean", default: false },
        filters: { type: "object" },
        threshold: { type: "number" },
        search_mode: { type: "string", enum: ["vector", "routed"] },
        bm25_k: { type: "number", default: 80 },
        hybrid_alpha: { type: "number", default: 0.55 },
        coverage_boost: { type: "number", default: 0.02 },
      },
      required: ["query"],
    },
  },
  {
    name: "mem0_search_recent",
    description: "Search shared Mem0 memory with client-side recency bias.",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string" },
        top_k: { type: "number", default: 10 },
        decay_days: { type: "number", default: 14 },
        semantic_weight: { type: "number", default: 0.7 },
        rerank: { type: "boolean", default: false },
      },
      required: ["query"],
    },
  },
  {
    name: "mem0_profile",
    description: "Return a recent sample from the shared Mem0/Qdrant store for the configured user.",
    inputSchema: {
      type: "object",
      properties: {
        limit: { type: "number", default: 30 },
      },
    },
  },
  {
    name: "mem0_conclude",
    description: "Store one explicit durable fact in shared Mem0 verbatim, using agent_id=codex.",
    inputSchema: {
      type: "object",
      properties: {
        conclusion: { type: "string" },
        memory_type: { type: "string", default: "fact" },
        drift: { type: "string" },
        metadata: { type: "object" },
      },
      required: ["conclusion"],
    },
  },
  {
    name: "mem0_health",
    description: "Check connectivity and configured shared Mem0/Qdrant targets.",
    inputSchema: { type: "object", properties: {} },
  },
];

let buffer = "";

async function handleMessage(msg) {
  if (!msg || msg.jsonrpc !== "2.0") return;
  if (msg.method === "initialize") {
    reply(msg.id, {
      protocolVersion: "2024-11-05",
      capabilities: { tools: {} },
      serverInfo: { name: "mem0-shared", version: "1.0.0" },
    });
    return;
  }
  if (msg.method === "tools/list") {
    reply(msg.id, { tools });
    return;
  }
  if (msg.method === "tools/call") {
    const name = msg.params?.name;
    const args = msg.params?.arguments ?? {};
    try {
      const handlers = {
        mem0_search: mem0Search,
        mem0_search_recent: mem0SearchRecent,
        mem0_profile: mem0Profile,
        mem0_conclude: mem0Conclude,
        mem0_health: mem0Health,
      };
      const handler = handlers[name];
      if (!handler) {
        fail(msg.id, -32601, `Unknown tool: ${name}`);
        return;
      }
      const text = await handler(args);
      reply(msg.id, { content: [{ type: "text", text }], isError: false });
    } catch (err) {
      reply(msg.id, {
        content: [{ type: "text", text: String(err?.message ?? err) }],
        isError: true,
      });
    }
    return;
  }
  if (msg.id !== undefined) fail(msg.id, -32601, `Unknown method: ${msg.method}`);
}

process.stdin.setEncoding("utf8");
process.stdin.on("data", async (chunk) => {
  buffer += chunk;
  let index;
  while ((index = buffer.indexOf("\n")) >= 0) {
    const line = buffer.slice(0, index).trim();
    buffer = buffer.slice(index + 1);
    if (!line) continue;
    try {
      await handleMessage(JSON.parse(line));
    } catch (err) {
      fail(null, -32700, String(err?.message ?? err));
    }
  }
});
