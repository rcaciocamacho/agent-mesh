#!/usr/bin/env python3
"""agent-mesh — servidor MCP (stdio) sobre la API del grafo.

Cierra el círculo: el proyecto nació como servidor MCP (codebase-memory) y se
quedó hablando solo HTTP con un cliente Python. Con esto, cualquier agente que
hable MCP (Hermes, Claude, el siguiente) usa la KB sin instalar nada:

    KB_BASE=http://192.168.0.45:8084 KB_TOKEN=*** python scripts/mcp_server.py

Protocolo: JSON-RPC 2.0 por líneas en stdin/stdout (MCP stdio).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
from client import Client  # noqa: E402

PROTOCOL = "2024-11-05"

TOOLS = [
    {"name": "kb_search",
     "description": "Búsqueda full-text en el grafo de conocimiento del homelab.",
     "inputSchema": {"type": "object", "required": ["q"], "properties": {
         "q": {"type": "string"}, "limit": {"type": "integer", "default": 8}}}},
    {"name": "kb_ask",
     "description": ("Pasajes citables para responder una pregunta. Devuelve "
                     "node_id para que cites la fuente."),
     "inputSchema": {"type": "object", "required": ["question"], "properties": {
         "question": {"type": "string"}, "limit": {"type": "integer", "default": 8}}}},
    {"name": "kb_graph",
     "description": "Vecinos de un nodo a N saltos.",
     "inputSchema": {"type": "object", "required": ["node_id"], "properties": {
         "node_id": {"type": "integer"}, "hops": {"type": "integer", "default": 1}}}},
    {"name": "kb_upsert",
     "description": "Crea o actualiza un nodo del grafo.",
     "inputSchema": {"type": "object", "required": ["label", "name"], "properties": {
         "label": {"type": "string"}, "name": {"type": "string"},
         "text": {"type": "string"}, "properties": {"type": "object"},
         "ttl_seconds": {"type": "integer"}}}},
    {"name": "kb_list",
     "description": "Listado paginado de nodos por label o prefijo.",
     "inputSchema": {"type": "object", "properties": {
         "label": {"type": "string"}, "prefix": {"type": "string"},
         "limit": {"type": "integer", "default": 50}}}},
    {"name": "kb_stats",
     "description": "¿Se usa la KB? Lecturas, escrituras, atribución y latencias.",
     "inputSchema": {"type": "object", "properties": {
         "days": {"type": "integer", "default": 7}}}},
]


def _kb() -> Client:
    return Client(os.environ.get("KB_BASE", "http://127.0.0.1:8084"),
                  token=os.environ.get("KB_TOKEN", ""), timeout=30)


def call_tool(name: str, a: dict) -> dict:
    kb = _kb()
    if name == "kb_search":
        return {"results": kb.search(a.get("q", ""), int(a.get("limit", 8)))}
    if name == "kb_ask":
        return kb.ask(a.get("question", ""), int(a.get("limit", 8)))
    if name == "kb_graph":
        return kb.graph(int(a["node_id"]), int(a.get("hops", 1)))
    if name == "kb_upsert":
        return kb.upsert_node(a["label"], a["name"], a.get("text", ""),
                              a.get("properties"),
                              ttl_seconds=a.get("ttl_seconds"))
    if name == "kb_list":
        return {"results": kb.list_nodes(a.get("label"), a.get("prefix"),
                                         int(a.get("limit", 50)))}
    if name == "kb_stats":
        return kb.stats(int(a.get("days", 7)))
    raise ValueError(f"herramienta desconocida: {name}")


def handle(req: dict) -> dict | None:
    method = req.get("method")
    rid = req.get("id")
    if rid is None:                       # notificación: no se responde
        return None
    try:
        if method == "initialize":
            result = {"protocolVersion": PROTOCOL,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "agent-mesh", "version": "1.0.0"}}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            p = req.get("params") or {}
            out = call_tool(p.get("name", ""), p.get("arguments") or {})
            result = {"content": [{"type": "text",
                                   "text": json.dumps(out, ensure_ascii=False)}],
                      "isError": False}
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32601, "message": f"método no soportado: {method}"}}
        return {"jsonrpc": "2.0", "id": rid, "result": result}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32000, "message": str(e)[:300]}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
