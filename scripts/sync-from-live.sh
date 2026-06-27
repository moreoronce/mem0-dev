#!/usr/bin/env bash
set -euo pipefail

DEST="/mnt/e/Github/mem0-dev"

cp /home/moreoronce/.hermes/plugins/mem0-local/__init__.py "$DEST/local/hermes-plugin/mem0-local/__init__.py"
cp /home/moreoronce/.hermes/plugins/mem0-local/plugin.yaml "$DEST/local/hermes-plugin/mem0-local/plugin.yaml"
cp /home/moreoronce/.hermes/skills/mem0/mem0/SKILL.md "$DEST/local/hermes-skills/mem0/SKILL.md"
cp /home/moreoronce/.hermes/skills/mem0/mem0-server-ops/SKILL.md "$DEST/local/hermes-skills/mem0-server-ops/SKILL.md"
cp /home/moreoronce/.mem0/config.json "$DEST/config/mem0-config.json"

python3 - <<'PY'
from pathlib import Path

src = Path("/home/moreoronce/.hermes/config.yaml")
out = Path("/mnt/e/Github/mem0-dev/config/hermes-config.mem0.snippet.yaml")
lines = src.read_text(errors="replace").splitlines()

keep = []
for idx, line in enumerate(lines, 1):
    if any(s in line.lower() for s in ["mem0", "qdrant", "memory_qwen3", "memory:"]):
        keep.append((max(1, idx - 3), min(len(lines), idx + 5)))

merged = []
for lo, hi in sorted(keep):
    if not merged or lo > merged[-1][1] + 1:
        merged.append([lo, hi])
    else:
        merged[-1][1] = max(merged[-1][1], hi)

chunks = []
for lo, hi in merged:
    chunks.append(f"# lines {lo}-{hi}")
    for i in range(lo, hi + 1):
        val = lines[i - 1]
        if any(k in val.lower() for k in ["api_key", "token", "secret", "password", "authorization"]):
            val = val.split(":", 1)[0] + ": <REDACTED>" if ":" in val else "<REDACTED>"
        chunks.append(val)
    chunks.append("")

out.write_text("\n".join(chunks), encoding="utf-8")
PY

ssh bypass "cat /opt/stacks/mem0/server.py" > "$DEST/production/server.py"
ssh bypass "cat /opt/stacks/mem0/compose.yaml" > "$DEST/production/compose.yaml"
ssh bypass "sed -E 's/^([^#=]*(API_KEY|TOKEN|SECRET|PASSWORD|KEY)[^=]*)=.*/\1=<REDACTED>/I' /opt/stacks/mem0/.env" > "$DEST/production/.env.redacted"
ssh bypass "date -Iseconds; docker ps --filter name=mem0 --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'; printf '\n# files\n'; ls -l /opt/stacks/mem0/server.py /opt/stacks/mem0/compose.yaml /opt/stacks/mem0/.env /opt/stacks/mem0/mem0_monit.jsonl 2>&1" > "$DEST/production/status.txt"
