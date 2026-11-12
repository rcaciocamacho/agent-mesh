"""Pruebas de la capa nueva: telemetría, ámbitos, histórico, /ask, aristas."""
import uuid

import pytest


def name(prefix="t"):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def put(client, headers, label, nm, text, **props):
    body = {"label": label, "name": nm, "text": text, "properties": props}
    r = client.put(f"/n/{label}/{nm}", json=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


# ── telemetría ────────────────────────────────────────────────────────────
def test_lectura_queda_registrada_en_stats(client, full):
    nm = name("telem")
    put(client, full, "Memoria", nm, "telemetria de prueba")
    assert client.get("/search", params={"q": "telemetria"}, headers=full).status_code == 200
    r = client.get("/stats", params={"days": 1}, headers=full)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["reads"] >= 1
    assert d["reads_by_action"].get("read.search", 0) >= 1
    assert d["veredicto"]


def test_stats_sin_auth_falla(client):
    assert client.get("/stats").status_code == 401


# ── ámbitos de sensibilidad ───────────────────────────────────────────────
def test_nodo_secreto_invisible_para_token_limitado(client, full, limited):
    nm = name("secreto")
    put(client, full, "Infra", nm, "clave wifi del rack inventada",
        sensitivity="secreto")
    visto_full = client.get("/search", params={"q": nm}, headers=full).json()["results"]
    visto_lim = client.get("/search", params={"q": nm}, headers=limited).json()["results"]
    assert any(r["name"] == nm for r in visto_full)
    assert not any(r["name"] == nm for r in visto_lim)


# ── histórico ─────────────────────────────────────────────────────────────
def test_historial_guarda_la_version_anterior(client, full):
    nm = name("hist")
    put(client, full, "Memoria", nm, "version uno")
    put(client, full, "Memoria", nm, "version dos")
    r = client.get(f"/history/Memoria/{nm}", headers=full)
    assert r.status_code == 200, r.text
    versions = r.json()["versions"]
    assert len(versions) == 1
    assert versions[0]["text"] == "version uno"


def test_reescritura_identica_no_ensucia_el_historial(client, full):
    nm = name("hist2")
    put(client, full, "Memoria", nm, "mismo texto")
    put(client, full, "Memoria", nm, "mismo texto")
    assert client.get(f"/history/Memoria/{nm}", headers=full).json()["versions"] == []


# ── /ask con citas ────────────────────────────────────────────────────────
def test_ask_devuelve_pasajes_citables(client, full):
    nm = name("ask")
    put(client, full, "Memoria", nm,
        "la conciliacion de festivos trabajados suma solo el rango del reporte")
    r = client.post("/ask", json={"question": "conciliacion festivos trabajados"},
                    headers=full)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["passages"], "sin pasajes"
    p = d["passages"][0]
    assert isinstance(p["node_id"], int)
    assert p["why"] and p["snippet"] is not None
    assert d["answer"] is None          # la síntesis la hace el agente


# ── tipos de arista ───────────────────────────────────────────────────────
def test_arista_con_tipo_catalogado(client, full):
    a = put(client, full, "Memoria", name("e1"), "origen")
    b = put(client, full, "Memoria", name("e2"), "destino")
    r = client.put("/e/DEPENDE_DE", json={"type": "DEPENDE_DE",
                                          "source": a["id"], "target": b["id"]},
                   headers=full)
    assert r.status_code == 200, r.text


def test_arista_desconocida_no_rompe_en_modo_tolerante(client, full):
    a = put(client, full, "Memoria", name("e3"), "origen")
    b = put(client, full, "Memoria", name("e4"), "destino")
    r = client.put("/e/INVENTADO", json={"type": "INVENTADO",
                                         "source": a["id"], "target": b["id"]},
                   headers=full)
    assert r.status_code == 200, r.text


# ── política (unitario) ───────────────────────────────────────────────────
def test_parse_tokens_retrocompatible():
    from policy import parse_tokens, ALL_SCOPES
    pairs = parse_tokens('{"viejo": "tok1", "nuevo": {"token": "tok2", "scopes": ["public"]}}',
                         legacy="leg")
    assert pairs["tok1"] == ("viejo", ALL_SCOPES)
    assert pairs["tok2"][1] == frozenset({"public"})
    assert pairs["leg"] == ("legacy", ALL_SCOPES)


def test_nivel_por_defecto_es_interno():
    from policy import node_level
    assert node_level({}) == "interno"
    assert node_level({"properties": {"sensitivity": "SECRETO"}}) == "secreto"
    assert node_level({"properties": {"sensitivity": "loquesea"}}) == "interno"


# ── MCP por HTTP ──────────────────────────────────────────────────────────
def test_mcp_http_initialize(client, full):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    headers=full)
    assert r.status_code == 200, r.text
    assert r.headers.get("Mcp-Session-Id")
    assert r.json()["result"]["serverInfo"]["name"] == "agent-mesh-http"


def test_mcp_http_tools_list(client, full):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    headers=full)
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"kb_search", "kb_ask", "kb_stats", "kb_list"} <= names


def test_mcp_http_call_queda_auditada(client, full):
    import json as _json
    put(client, full, "Memoria", name("mcp"), "contenido consultado por mcp")
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "kb_search",
                                             "arguments": {"q": "contenido consultado",
                                                           "limit": 2}}},
                    headers=full)
    payload = _json.loads(r.json()["result"]["content"][0]["text"])
    assert payload["results"]
    st = client.get("/stats", params={"days": 1}, headers=full).json()
    assert st["reads_by_action"].get("read.search", 0) >= 1


def test_mcp_http_notificacion_202(client, full):
    r = client.post("/mcp", json={"jsonrpc": "2.0",
                                  "method": "notifications/initialized"}, headers=full)
    assert r.status_code == 202


def test_mcp_http_sin_token_401(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
