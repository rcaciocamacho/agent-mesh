#!/usr/bin/env python3
"""E2E de los endpoints /doc* (alta, idempotencia, reingesta, cita, filtro, MCP, borrado).

Uso:  python3 scripts/test_doc_api.py [BASE] [emb_url]
      BASE por defecto http://127.0.0.1:8084 ; emb_url por defecto KB_DOC_EMBED_URL
      o http://127.0.0.1:11434.  NO usar contra producción con datos reales: crea y
      borra el documento `reglamento-de-prueba`.
"""
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("KB_BASE", "http://127.0.0.1:8084").split(",")[0]
EMBED = (sys.argv[2] if len(sys.argv) > 2
         else os.environ.get("KB_DOC_EMBED_URL", "http://127.0.0.1:11434"))
TOKEN = os.environ.get("KB_TOKEN", "")


def req(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def emb(textos):
    data = json.dumps({"model": "nomic-embed-text", "input": textos}).encode()
    r = urllib.request.Request(EMBED + "/api/embed", data=data,
                               headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(r, timeout=120) as resp:
        return json.loads(resp.read().decode())["embeddings"]


CH = [
    {"seq": 0, "page_from": 1, "page_to": 1, "section": "1. Ámbito de aplicación",
     "text": "Este reglamento regula el uso de la tarjeta de acceso a las instalaciones del hotel y "
             "el procedimiento de devolución de la tarjeta al finalizar la relación laboral."},
    {"seq": 1, "page_from": 3, "page_to": 3, "section": "2. Plazos de vacaciones",
     "text": "Las solicitudes de vacaciones deben presentarse con al menos quince días naturales de "
             "antelación. La aprobación corresponde al jefe de departamento y al director de hotel."},
    {"seq": 2, "page_from": 7, "page_to": 8, "section": "3. Uso del vestuario",
     "text": "El uniforme se entrega en el almacén de ropa. La lavandería interna renueva la ropa "
             "de trabajo todos los martes y jueves."},
]
vecs = emb([c["text"] for c in CH])
for c, v in zip(CH, vecs):
    c["embedding"] = [round(float(x), 5) for x in v]

sha = hashlib.sha256(b"doc-reglamento-prueba-v1").hexdigest()
doc = {"slug": "reglamento-de-prueba", "title": "Reglamento de prueba",
       "kind": "txt", "sha256": sha,
       "content_sha": hashlib.sha256(b"reglamento-contenido").hexdigest(),
       "source": "prueba/reglamento.txt",
       "size_bytes": 1234, "pages": 8, "tags": ["prueba-e2e"],
       "properties": {"origen": "test_doc_api"}}

req("DELETE", "/documents/reglamento-de-prueba")
st, out = req("POST", "/documents", {**doc, "chunks": CH})
print("1) alta:", st, {k: out.get(k) for k in ("slug", "version", "chunks", "existed", "node_id")})
st, out = req("POST", "/documents", {**doc, "chunks": CH})
print("2) idempotencia (unchanged=True):", st, {k: out.get(k) for k in ("existed", "unchanged", "version", "chunks")})
st, lst = req("GET", "/documents?tag=prueba-e2e")
print("3) listado:", st, lst.get("count"))
st, d = req("GET", "/documents/reglamento-de-prueba")
print("4) detalle secciones:", st, [(s["section"], s["page_from"], s["page_to"]) for s in d.get("secciones", [])])
st, rd = req("GET", "/documents/reglamento-de-prueba/read?offset=0&limit=2")
print("5) read:", st, rd.get("total_chunks"), len(rd.get("chunks", [])))
st, a = req("POST", "/doc/ask?limit=3", {"question": "¿Con cuánta antelación hay que pedir las vacaciones?"})
ok = bool(a.get("passages")) and a["passages"][0]["page_from"] == 3 and a["passages"][0]["section"] == "2. Plazos de vacaciones"
print("6) /doc/ask top1 correcto (pág 3, sección Plazos):", st, ok,
      [(p["slug"], p["page_from"], p["section"], p["why"]) for p in a.get("passages", [])[:2]],
      a.get("coverage"))
st, a2 = req("POST", "/doc/ask?limit=3", {"question": "plazo solicitud vacaciones", "doc": "reglamento-de-prueba"})
print("7) /doc/ask filtro doc:", st, [p["slug"] for p in a2.get("passages", [])])
st, s = req("POST", "/doc/search?limit=3", {"q": "lavandería martes jueves"})
print("8) /doc/search:", st, [(p["page_from"], p["section"]) for p in s.get("results", [])])
sha2 = hashlib.sha256(b"doc-reglamento-prueba-v2").hexdigest()
ch2 = [dict(CH[1])]
ch2[0]["seq"] = 0
st, r2 = req("POST", "/documents", {**doc, "sha256": sha2, "chunks": ch2})
print("9) reingesta version=2:", st, r2.get("version"), r2.get("chunks"), r2.get("existed"))
st, d2 = req("GET", "/documents/reglamento-de-prueba")
print("10) tras reingesta:", d2.get("version"), d2.get("chunks"), (d2.get("prev_sha256") or "")[:8])
# anti-duplicado: el mismo contenido con otro nombre no crea un segundo documento
st, dup = req("POST", "/documents", {**doc, "slug": "reglamento-copia", "chunks": ch2})
print("10b) duplicado con otro slug → duplicate_of:", st, dup.get("duplicate_of"),
      "unchanged:", dup.get("unchanged"))
st, lc = req("GET", "/documents?q=reglamento-copia")
print("10c) la copia NO está en el listado:", st, lc.get("count"))
st, lk = req("GET", f"/documents/lookup?sha={sha2}")
print("10d) lookup por sha:", st, lk.get("found"), lk.get("slug"), "version", lk.get("version"))
st, m = req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
names = [t["name"] for t in m.get("result", {}).get("tools", [])]
print("11) MCP doc tools:", [n for n in names if "doc" in n])
st, dl = req("DELETE", "/documents/reglamento-de-prueba")
st, lst2 = req("GET", "/documents?q=reglamento-de-prueba")
print("12) delete + listado:", st, dl.get("deleted"), lst2.get("count"))
st, ask_g = req("POST", "/ask?limit=2", {"question": "reglamento"})
print("13) /ask del grafo sigue respondiendo:", st, "passages", len(ask_g.get("passages", [])))
