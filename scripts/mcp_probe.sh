#!/usr/bin/env bash
# Verifica el servidor MCP de agent-mesh de punta a punta.
#
#   KB_BASE=http://192.168.0.45:8084 KB_TOKEN=*** ./scripts/mcp_probe.sh
#
# Comprueba que el servidor arranca, anuncia sus herramientas y que una de ellas
# devuelve DATOS REALES (no basta con "conecta": un servidor que arranca y
# responde vacío pasaría una prueba ingenua).
set -euo pipefail

PY="${PYTHON:-python3}"
HERE="$(cd "$(dirname "$0")" && pwd)"

OUT=$(printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"kb_search","arguments":{"q":"agent-mesh","limit":2}}}' \
  | "$PY" "$HERE/mcp_server.py")

# ojo: el intérprete no puede leer el programa y los datos por el mismo stdin;
# los datos van por variable de entorno.
MCP_OUT="$OUT" "$PY" - <<'PY'
import json, os, sys
lines = [json.loads(l) for l in os.environ["MCP_OUT"].splitlines() if l.strip()]
bye = {m.get("id"): m for m in lines}

assert 1 in bye and "serverInfo" in bye[1]["result"], "initialize falló"
tools = bye[2]["result"]["tools"]
assert len(tools) >= 5, f"solo {len(tools)} herramientas"
names = [t["name"] for t in tools]

res = bye[3]
if "error" in res:
    print(f"FALLO en tools/call: {res['error']['message'][:120]}")
    sys.exit(1)
payload = json.loads(res["result"]["content"][0]["text"])
n = len(payload.get("results", []))
assert n > 0, "la búsqueda de control no devolvió resultados"
print(f"OK  servidor={bye[1]['result']['serverInfo']['name']} "
      f"herramientas={len(names)} ({', '.join(names)}) "
      f"busqueda_control={n} resultado(s)")
PY
