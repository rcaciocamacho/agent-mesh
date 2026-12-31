"""
agent-mesh — servicio HTTP del knowledge graph compartido.

Autoridad única de escritura. Los agentes (Hermes local/rack, Mako, JARVIS)
leen y escriben aquí; todos comparten la misma BD.

Diseño: docs/specs/agent-mesh-design.md · Mejoras: docs/specs/spec-02-mejoras.md
F0 migraciones versionadas · F1 pgvector (fail-soft) · F2 TTL+conversaciones
F3 tokens por agente + audit · F5 optimistic locking (If-Match).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from store import Store, ConflictError
from telemetry import timer, audit_read, summarize
from policy import edge_type_ok, filter_nodes, parse_tokens, ALL_SCOPES
from ask import ask as ask_query
from documents import doc_ask as doc_ask_query, doc_search as doc_search_query

DB_PATH = os.environ.get("KB_DSN", "postgresql://kb:***@localhost:5432/agentmesh")
KB_TOKEN = os.environ.get("KB_TOKEN", "")          # legacy: token único ("" = auth off)
KB_TOKENS = os.environ.get("KB_TOKENS", "")        # F3: JSON {"agente": "token", ...}
REDIS_URL = os.environ.get("KB_REDIS_URL", "")     # "" = sin notificaciones
KB_CHANNEL = os.environ.get("KB_CHANNEL", "kb:changes")
TTL_SWEEP_SECONDS = int(os.environ.get("KB_TTL_SWEEP", "300"))  # F2: barrendero

_store: Store | None = None

# ── Redis (avisos best-effort; nunca tumbar un write) ─────────────────────
def _redis_pub(msg: str):
    if not REDIS_URL:
        return
    try:
        import redis
        r = redis.Redis.from_url(REDIS_URL)
        # F6: además de pub/sub, XADD a un stream (los listeners tardíos no pierden nada)
        try:
            r.xadd(KB_CHANNEL + ":stream", {"msg": msg}, maxlen=1000)
        except Exception:
            pass
        r.publish(KB_CHANNEL, msg)
        r.close()
    except Exception as e:
        print(f"[kb] ⚠️ redis pub falló: {e}")

# ── auth: token único (legacy) o tokens por agente (F3) ───────────────────
_AGENTS: dict[str, str] = {}                        # token -> agente
_AGENT_SCOPES: dict[str, frozenset[str]] = {}      # token -> ámbitos

LEGACY_ALLOWED = os.environ.get("KB_ALLOW_LEGACY", "1") == "1"


def _load_agents() -> None:
    """Carga los tokens por agente y sus ámbitos (retrocompatible)."""
    _AGENTS.clear()
    _AGENT_SCOPES.clear()
    pairs = parse_tokens(KB_TOKENS, KB_TOKEN if LEGACY_ALLOWED else "")
    for tok, (agent, scopes) in pairs.items():
        _AGENTS[tok] = agent
        _AGENT_SCOPES[tok] = scopes
        if agent != "legacy":
            try:
                _store.register_agent(tok, agent)
            except Exception as e:
                print(f"[kb] aviso: no se pudo registrar el agente {agent}: {e}")
    if not LEGACY_ALLOWED and KB_TOKEN:
        print("[kb] KB_ALLOW_LEGACY=0: el token único ya no se acepta")


def _auth2(authorization: str | None) -> tuple[str | None, frozenset[str]]:
    """Devuelve (agente, ámbitos). Sin tokens configurados, auth desactivada."""
    if not _AGENTS:
        return None, ALL_SCOPES
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "token inválido o ausente")
    token = authorization.removeprefix("Bearer ").strip()
    agent = _AGENTS.get(token)
    if agent is None:
        raise HTTPException(401, "token inválido o ausente")
    return agent, _AGENT_SCOPES.get(token, ALL_SCOPES)


def _check_auth(authorization: str | None) -> str | None:
    """Compatibilidad: solo el agente."""
    return _auth2(authorization)[0]


# ── modelos ────────────────────────────────────────────────────────────────
class NodeIn(BaseModel):
    label: str
    name: str
    text: str = ""
    properties: dict | None = None
    ttl_seconds: int | None = None      # F2: efímero (0/None = durable)
    if_match: int | None = None         # F5: optimistic locking (version esperada)

class EdgeIn(BaseModel):
    type: str
    source: int
    target: int
    properties: dict | None = None

class ConversationIn(BaseModel):
    resumen: str
    lang: str = "es"
    meta: dict | None = None


class DocChunkIn(BaseModel):
    seq: int
    page_from: int | None = None
    page_to: int | None = None
    section: str | None = None
    text: str
    embedding: list[float] | None = None


class DocumentIn(BaseModel):
    slug: str | None = None
    title: str
    kind: str = "txt"
    sha256: str
    content_sha: str | None = None
    source: str | None = None
    size_bytes: int | None = None
    pages: int | None = None
    tags: list[str] = Field(default_factory=list)
    scopes: list[str] = Field(default_factory=lambda: ["*"])
    properties: dict | None = None
    chunks: list[DocChunkIn] = Field(default_factory=list)

# ── barrendero TTL (F2) ────────────────────────────────────────────────────
async def _ttl_sweeper():
    while True:
        try:
            n = _store.cleanup_expired()
            if n:
                print(f"[kb] 🧹 barrendero TTL: {n} nodo(s) expirado(s) purgado(s)")
        except Exception as e:
            print(f"[kb] ⚠️ barrendero TTL falló: {e}")
        await asyncio.sleep(TTL_SWEEP_SECONDS)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _store
    _store = Store(DB_PATH)
    try:
        _store.backfill_embeddings()
    except Exception as e:
        print(f"[kb] ⚠️ backfill embeddings falló: {e}")
    _load_agents()
    task = asyncio.create_task(_ttl_sweeper())
    yield
    task.cancel()
    _store.close()

app = FastAPI(title="agent-mesh", version="0.2.0", lifespan=lifespan)

def store() -> Store:
    if _store is None:
        raise HTTPException(503, "store no inicializado")
    return _store

def _audit(agent: str | None, action: str, detail: dict | None = None):
    try:
        store().audit(agent or "anonymous", action, detail)
    except Exception as e:
        print(f"[kb] ⚠️ audit falló: {e}")

@app.get("/health")
def health():
    try:
        c = store().counts()
        return {"status": "ok", **c}
    except Exception as e:
        raise HTTPException(503, str(e))

@app.get("/schema")
def schema(authorization: str | None = Header(None)):
    _check_auth(authorization)
    return store().schema()

@app.get("/tools")
def tools(authorization: str | None = Header(None)):
    """Qué herramientas ofrece el mesh. Hoy: devkit, el estado del día a día."""
    _check_auth(authorization)
    return {
        "herramientas": [
            {
                "nombre": "devkit",
                "descripcion": "estado, gates, revisión de diff, E2E y pre-push por proyecto",
                "ruta": "/tools/devkit.py",
                "uso": "curl -fsSL -H 'Authorization: Bearer <token>' <mesh>/tools/devkit.py -o ~/bin/devkit && chmod +x ~/bin/devkit",
            }
        ]
    }


@app.get("/tools/devkit.py")
def devkit_py(authorization: str | None = Header(None)):
    """El script tal cual: un agente lo descarga y lo ejecuta sin instalar nada más."""
    _check_auth(authorization)
    fuente = Path(__file__).with_name("devkit.py")
    if not fuente.exists():
        raise HTTPException(status_code=503, detail="devkit no está en la imagen")
    return PlainTextResponse(fuente.read_text(encoding="utf-8"), media_type="text/plain")


@app.put("/n/{label}/{name}")
def put_node(label: str, name: str, body: NodeIn,
             authorization: str | None = Header(None)):
    agent = _check_auth(authorization)
    try:
        res = store().upsert_node(body.label or label, body.name or name,
                                  body.text, body.properties,
                                  ttl_seconds=body.ttl_seconds,
                                  if_match=body.if_match,
                                  agent=agent)
    except ConflictError as e:
        raise HTTPException(409, str(e))
    _redis_pub(json_change("node", label, name))
    _audit(agent, "node.upsert", {"label": label, "name": name,
                                  "id": res["id"], "version": res["version"]})
    return res

@app.delete("/n/{label}/{name}")
def del_node(label: str, name: str, authorization: str | None = Header(None)):
    agent = _check_auth(authorization)
    ok = store().delete_node(label, name)
    if ok:
        _redis_pub(json_change("node_delete", label, name))
        _audit(agent, "node.delete", {"label": label, "name": name})
    return {"deleted": ok}

@app.put("/e/{etype}")
def put_edge(etype: str, body: EdgeIn, authorization: str | None = Header(None)):
    agent = _check_auth(authorization)
    ok, motivo = edge_type_ok(body.type or etype)
    if not ok:
        raise HTTPException(422, motivo or "tipo de arista no permitido")
    eid = store().upsert_edge(body.type or etype,
                              body.source, body.target, body.properties)
    _redis_pub(json_change("edge", body.type or etype, f"{body.source}->{body.target}"))
    _audit(agent, "edge.upsert", {"type": body.type or etype,
                                  "source": body.source, "target": body.target,
                                  "id": eid})
    return {"id": eid, "type": body.type or etype}

# ── conversaciones (F2) ────────────────────────────────────────────────────
@app.put("/conversations/{session_id}")
def put_conversation(session_id: str, body: ConversationIn,
                     authorization: str | None = Header(None)):
    agent = _check_auth(authorization)
    cid = store().upsert_conversation(session_id, body.resumen,
                                      body.lang, body.meta)
    _audit(agent, "conversation.upsert", {"session_id": session_id, "id": cid})
    return {"id": cid, "session_id": session_id}

@app.get("/conversations/{session_id}")
def get_conversation(session_id: str, authorization: str | None = Header(None)):
    _check_auth(authorization)
    c = store().get_conversation(session_id)
    if c is None:
        raise HTTPException(404, "conversación no encontrada")
    return c

@app.delete("/conversations/{session_id}")
def del_conversation(session_id: str, authorization: str | None = Header(None)):
    agent = _check_auth(authorization)
    ok = store().delete_conversation(session_id)
    if ok:
        _audit(agent, "conversation.delete", {"session_id": session_id})
    return {"deleted": ok}

# ── búsqueda / similaridad / grafo ─────────────────────────────────────────
@app.get("/search")
def search(q: str = Query(...), limit: int = Query(10, ge=1, le=100),
           full: int = Query(0, ge=0, le=1),
           authorization: str | None = Header(None)):
    agent, scopes = _auth2(authorization)
    with timer() as t:
        # si el token tiene ámbitos limitados se pide de más y se recorta
        pool = limit if scopes >= ALL_SCOPES else limit * 4
        rows = filter_nodes(store().search(q, pool, full=bool(full)), scopes)[:limit]
    audit_read(store, agent, "read.search", {"q": q, "n": len(rows),
                                             "full": bool(full)}, t["ms"])
    return {"query": q, "full": bool(full), "results": rows}

@app.post("/similar")
def similar(body: dict, limit: int = Query(10, ge=1, le=100),
            authorization: str | None = Header(None)):
    agent, scopes = _auth2(authorization)
    text = (body or {}).get("text", "").strip()
    if not text:
        raise HTTPException(422, "campo 'text' requerido")
    with timer() as t:
        pool = limit if scopes >= ALL_SCOPES else limit * 4
        rows = filter_nodes(store().similar(text, pool), scopes)[:limit]
    audit_read(store, agent, "read.similar", {"q": text, "n": len(rows)}, t["ms"])
    return {"query": text, "results": rows}

@app.post("/graph")
def graph(node: int, hops: int = Query(1, ge=1, le=5), limit: int = Query(50, le=200),
          authorization: str | None = Header(None)):
    agent, scopes = _auth2(authorization)
    with timer() as t:
        out = store().neighbors(node, hops, limit)
        if isinstance(out, dict) and out.get("nodes"):
            out["nodes"] = filter_nodes(out["nodes"], scopes)
    audit_read(store, agent, "read.graph",
               {"node": node, "hops": hops,
                "n": len(out.get("nodes", [])) if isinstance(out, dict) else 0}, t["ms"])
    return out

@app.get("/nodes")
def list_nodes(label: str | None = Query(None), prefix: str | None = Query(None),
               limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
               authorization: str | None = Header(None)):
    """Listado paginado por label/prefijo (mantenimiento y exploración)."""
    agent, scopes = _auth2(authorization)
    with timer() as t:
        rows = filter_nodes(store().list_nodes(label, prefix, limit, offset), scopes)
    audit_read(store, agent, "read.search",
               {"q": f"list:{label or '*'}/{prefix or '*'}", "n": len(rows)}, t["ms"])
    return {"count": len(rows), "limit": limit, "offset": offset, "results": rows}


@app.post("/ask")
def ask_endpoint(body: dict, limit: int = Query(8, ge=1, le=30),
                 hops: int = Query(1, ge=0, le=2),
                 authorization: str | None = Header(None)):
    """Recuperación con citas (sin LLM): pasajes citables por `node_id`."""
    agent, scopes = _auth2(authorization)
    question = str((body or {}).get("question") or (body or {}).get("q") or "").strip()
    if not question:
        raise HTTPException(422, "campo 'question' requerido")
    with timer() as t:
        out = ask_query(store(), question, limit=limit, hops=hops, scopes=scopes)
    audit_read(store, agent, "read.ask",
               {"q": question, "n": len(out.get("passages", []))}, t["ms"])
    return out


@app.get("/stats")
def stats(days: int = Query(7, ge=1, le=90),
          authorization: str | None = Header(None)):
    """¿Se usa la KB? Lecturas, escrituras, atribución, latencias y top queries."""
    agent, _scopes = _auth2(authorization)
    rows = store().audit_window(days)
    out = summarize(rows, days)
    out["totals"] = store().counts()
    audit_read(store, agent, "read.stats", {"days": days}, 0)
    return out


@app.get("/history/{label}/{name}")
def history(label: str, name: str, limit: int = Query(20, ge=1, le=200),
            authorization: str | None = Header(None)):
    """Versiones anteriores de un nodo (qué sabíamos antes)."""
    agent, scopes = _auth2(authorization)
    with timer() as t:
        versions = store().history(label, name, limit)
    versions = [v for v in versions
                if filter_nodes([{"properties": v.get("properties")}], scopes)]
    audit_read(store, agent, "read.history",
               {"label": label, "name": name, "n": len(versions)}, t["ms"])
    return {"label": label, "name": name, "versions": versions}


# ── documentos completos (migración 008) ───────────────────────────────────
def _docs_store() -> Store:
    st = store()
    if not st.docs:
        raise HTTPException(503, "documentos no disponibles (migración 008 no aplicada)")
    return st


def _slugify(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\.[a-z0-9]{1,8}$", "", s)
    s = re.sub(r"[^a-z0-9áéíóúüñ]+", "-", s)
    s = s.strip("-")
    return s[:120] or "documento"


def _mirror_document(st: Store, doc: dict, version: int, chunks: list[dict],
                     agent: str | None) -> int:
    """Nodo espejo Documento/<slug>: el documento queda descubrible por
    kb_search/kb_ask y enlazable; los fragmentos NO se copian al grafo."""
    secs: list[str] = []
    for c in chunks:
        s = (c.get("section") or "").strip()
        if s and s not in secs:
            secs.append(s)
    text = (f"{doc['title']} — documento {doc['kind']}"
            f" ({doc.get('pages') or '?'} págs, {len(chunks)} fragmentos, v{version})\n"
            + "\n".join(secs[:80]))
    props = dict(doc.get("properties") or {})
    props.update({"sha256": doc["sha256"], "version": version, "kind": doc["kind"],
                  "pages": doc.get("pages"), "chunks": len(chunks),
                  "tags": doc.get("tags") or [], "source": doc.get("source")})
    node = st.upsert_node("Documento", doc["slug"], text=text[:28000],
                          properties=props, agent=agent)
    for rel in (props.get("relacionado_con") or []):
        try:
            st.upsert_edge("RELACIONADO_CON", node["id"], int(rel))
        except Exception:
            pass
    return node["id"]


@app.post("/documents")
def post_document(body: DocumentIn, authorization: str | None = Header(None)):
    agent, _scopes = _auth2(authorization)
    st = _docs_store()
    if not re.fullmatch(r"[0-9a-f]{64}", body.sha256 or ""):
        raise HTTPException(422, "sha256 debe ser hex de 64 caracteres")
    if body.content_sha is not None and not re.fullmatch(r"[0-9a-f]{64}", body.content_sha):
        raise HTTPException(422, "content_sha debe ser hex de 64 caracteres")
    if not body.chunks:
        raise HTTPException(422, "chunks requerido (al menos 1)")
    if len(body.chunks) > 3000:
        raise HTTPException(422, "demasiados fragmentos (máximo 3000)")
    seqs = [c.seq for c in body.chunks]
    if len(set(seqs)) != len(seqs):
        raise HTTPException(422, "seq duplicado")
    for c in body.chunks:
        if not (c.text or "").strip():
            raise HTTPException(422, f"fragmento {c.seq} vacío")
        if c.embedding is not None and len(c.embedding) != 768:
            raise HTTPException(422, f"fragmento {c.seq}: se esperaban 768 dimensiones")
    slug = _slugify(body.slug or body.title)
    doc = {"slug": slug, "title": body.title, "kind": body.kind,
           "source": body.source, "sha256": body.sha256,
           "content_sha": body.content_sha,
           "size_bytes": body.size_bytes, "pages": body.pages,
           "tags": body.tags, "scopes": body.scopes,
           "properties": body.properties or {}}
    chunks = [c.model_dump() for c in body.chunks]
    res = st.upsert_document(doc, chunks, agent)
    if not res.get("unchanged"):
        res["node_id"] = _mirror_document(st, doc, res["version"], chunks, agent)
    _audit(agent, "doc.upsert", {"slug": slug, "version": res["version"],
                                 "chunks": res["chunks"], "existed": res["existed"],
                                 "unchanged": res.get("unchanged"),
                                 "duplicate_of": res.get("duplicate_of")})
    return res


@app.get("/documents/lookup")
def lookup_document(sha: str | None = Query(None), content_sha: str | None = Query(None),
                    authorization: str | None = Header(None)):
    """¿Ya está ingerido este fichero (sha256) o este texto (content_sha)?
    Se consulta ANTES de extraer para no duplicar ni gastar trabajo."""
    agent, _scopes = _auth2(authorization)
    found = _docs_store().find_document_by(sha=sha, content_sha=content_sha)
    _audit(agent, "doc.lookup", {"sha": (sha or "")[:12],
                                 "content_sha": (content_sha or "")[:12],
                                 "found": bool(found)})
    if not found:
        return {"found": False}
    return {"found": True, **found}


@app.get("/documents")
def get_documents(tag: str | None = Query(None), q: str | None = Query(None),
                  limit: int = Query(100, ge=1, le=500),
                  offset: int = Query(0, ge=0),
                  authorization: str | None = Header(None)):
    agent, _scopes = _auth2(authorization)
    rows = _docs_store().list_documents(tag, q, limit, offset)
    _audit(agent, "doc.list", {"tag": tag, "q": q, "n": len(rows)})
    return {"count": len(rows), "limit": limit, "offset": offset, "results": rows}


@app.get("/documents/{slug}")
def get_document(slug: str, authorization: str | None = Header(None)):
    agent, _scopes = _auth2(authorization)
    out = _docs_store().get_document(slug)
    if out is None:
        raise HTTPException(404, "documento no encontrado")
    _audit(agent, "doc.read", {"slug": slug, "kind": "meta"})
    return out


@app.get("/documents/{slug}/read")
def read_document(slug: str, chunk: int | None = Query(None),
                  offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200),
                  authorization: str | None = Header(None)):
    agent, _scopes = _auth2(authorization)
    out = _docs_store().doc_read(slug, chunk, offset, limit)
    if out is None:
        raise HTTPException(404, "documento o fragmento no encontrado")
    _audit(agent, "doc.read", {"slug": slug, "chunk": chunk})
    return out


@app.delete("/documents/{slug}")
def delete_document(slug: str, authorization: str | None = Header(None)):
    agent, _scopes = _auth2(authorization)
    st = _docs_store()
    ok = st.delete_document(slug)
    if ok:
        st.delete_node("Documento", slug)
        _audit(agent, "doc.delete", {"slug": slug})
    return {"deleted": ok, "slug": slug}


@app.post("/doc/search")
def doc_search_endpoint(body: dict, limit: int = Query(8, ge=1, le=50),
                        authorization: str | None = Header(None)):
    agent, _scopes = _auth2(authorization)
    st = _docs_store()
    q = str(body.get("q") or body.get("question") or "").strip()
    if not q:
        raise HTTPException(422, "campo 'q' requerido")
    with timer() as t:
        out = doc_search_query(st, q, limit=limit, doc=body.get("doc"),
                               tags=body.get("tags"))
    audit_read(store(), agent, "doc.search",
               {"q": q, "n": len(out.get("results", [])), "doc": body.get("doc")},
               t["ms"])
    return out


@app.post("/doc/ask")
def doc_ask_endpoint(body: dict, limit: int = Query(8, ge=1, le=30),
                     authorization: str | None = Header(None)):
    agent, _scopes = _auth2(authorization)
    st = _docs_store()
    question = str(body.get("question") or body.get("q") or "").strip()
    if not question:
        raise HTTPException(422, "campo 'question' requerido")
    with timer() as t:
        out = doc_ask_query(st, question, limit=limit, doc=body.get("doc"),
                            tags=body.get("tags"))
    audit_read(store(), agent, "doc.ask",
               {"q": question, "n": len(out.get("passages", [])),
                "doc": body.get("doc")}, t["ms"])
    return out


# ── transporte MCP por HTTP (mismos herramientas que el stdio) ─────────────
from mcp_http import build_router  # noqa: E402

app.include_router(build_router(store, _auth2))


def json_change(kind: str, label: str, name: str) -> str:
    return json.dumps({"kind": kind, "label": label, "name": name})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("KB_PORT", "8084")))
