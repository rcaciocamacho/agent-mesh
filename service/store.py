"""
agent-mesh — store PostgreSQL (grafo + FTS + vectores) para el knowledge graph.

PostgreSQL en TrueNAS (nativo de red, gestiona la concurrencia). El servicio HTTP
es la autoridad única de escritura; los agentes solo hablan con la API.

Spec 02 (mejoras):
  F0  migraciones versionadas → service/migrations.py
  F1  pgvector HNSW: similar() usa `<=>` en SQL cuando la extensión está
      activa; si no, cae al coseno Python (fail-soft, comportamiento previo).
  F2  TTL: expires_at por nodo + cleanup_expired(); conversaciones con resumen.
  F3  tokens por agente + audit_log.
  F5  optimistic locking: version + if_match (409 si desactualizado).

Config: KB_DSN (postgres://...) — ver .env.example.
"""

from __future__ import annotations

import os
import re

import json
import time
from contextlib import contextmanager

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from embeddings import embed, cosine
from migrations import apply_migrations, pgvector_active

_FTS_SOURCE = ("coalesce(label,'')||' '||coalesce(name,'')||' '||coalesce(text,'')")

STORE_JSONB = os.environ.get("KB_STORE_JSONB", "1") == "1"


def _fts_expr() -> str:
    return f"to_tsvector('spanish', {_FTS_SOURCE})"

class ConflictError(Exception):
    """Versión desactualizada en escritura (optimistic locking, HTTP 409)."""

class Store:
    """Graph + full-text + vectores sobre PostgreSQL (pool de conexiones)."""

    def __init__(self, dsn: str):
        # row_factory=dict_row desde el pool: todas las conexiones (incluidas
        # las de apply_migrations) devuelven dicts con claves por nombre.
        self.pool = ConnectionPool(dsn, min_size=1, max_size=8, open=False,
                                   kwargs={"row_factory": dict_row})
        self.pool.open()
        with self.pool.connection() as conn:
            # F0: aplicar migraciones versionadas (idempotente)
            apply_migrations(self.pool)
            self.pgvector = pgvector_active(self.pool)
            # F6: columna tsv generada. Si la migración 006 no pudo aplicarse,
            # se cae al cálculo al vuelo (comportamiento anterior).
            self.tsv = bool(conn.execute(
                "SELECT 1 FROM information_schema.columns"
                " WHERE table_name='nodes' AND column_name='tsv'").fetchone())
            # documentos (migración 008): tablas propias. Si la migración quedó
            # skipped, el servicio sigue y /doc* responde 503 (no tumba nada).
            self.docs = bool(conn.execute(
                "SELECT 1 FROM information_schema.tables"
                " WHERE table_name='documents'").fetchone()) and bool(conn.execute(
                "SELECT 1 FROM information_schema.tables"
                " WHERE table_name='document_chunks'").fetchone())
            self.doc_pgvector = bool(conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_name='document_chunks'"
                " AND column_name='embedding_vec'").fetchone()) if self.docs else False
        print(f"[kb] pgvector activo: {self.pgvector} · tsv almacenado: {self.tsv}"
              f" · documentos: {self.docs} (pgvector {self.doc_pgvector})")

    @contextmanager
    def _c(self):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            yield cur
            conn.commit()

    # ── nodos ──────────────────────────────────────────────────────────────
    def upsert_node(self, label: str, name: str, text: str = "",
                    properties: dict | None = None, ttl_seconds: int | None = None,
                    if_match: int | None = None, agent: str | None = None) -> dict:
        """Upsert nodo. ttl_seconds>0 → expires_at = now()+ttl (nodo efímero).

        if_match: optimistic locking — si la versión actual no coincide,
        lanza ConflictError (HTTP 409) en vez de pisar la escritura.
        Devuelve {"id", "label", "name", "version"}.
        """
        props = json.dumps(properties or {}, ensure_ascii=False)
        emb = json.dumps(embed(f"{label} {name} {text}"))
        # pgvector guarda el vector en su columna; el jsonb duplicaba los 1.453
        # embeddings sin que nadie lo leyera (solo lo usa el fallback sin pgvector).
        store_jsonb = (not self.pgvector) or STORE_JSONB
        emb_jsonb = emb if store_jsonb else None
        vec_cols = ", embedding_vec" if self.pgvector else ""
        vec_vals = ", %s::vector" if self.pgvector else ""
        vec_set = (", embedding_vec=EXCLUDED.embedding_vec"
                   if self.pgvector else "")
        with self._c() as cur:
            if if_match is not None:
                cur.execute("SELECT version FROM nodes WHERE label=%s AND name=%s",
                            (label, name))
                row = cur.fetchone()
                if row is None:
                    # no existe: crear es seguro (nadie lo ha pisado aún)
                    pass
                elif row["version"] != if_match:
                    raise ConflictError(
                        f"versión {if_match} obsoleta (actual {row['version']})")
            self._record_history(cur, label, name, text, props, agent)
            params = [label, name, text, props, emb_jsonb]
            if self.pgvector:
                params.append(emb)
            if ttl_seconds:
                params.append(ttl_seconds)
                cur.execute(
                    f"INSERT INTO nodes(label, name, text, properties, embedding"
                    f"{vec_cols}, updated_at, expires_at)"
                    f" VALUES (%s,%s,%s,%s::jsonb,%s::jsonb{vec_vals}, now(),"
                    f" now() + make_interval(secs => %s))"
                    f" ON CONFLICT (label, name) DO UPDATE SET"
                    f"   text=EXCLUDED.text, properties=EXCLUDED.properties,"
                    f"   embedding=EXCLUDED.embedding{vec_set},"
                    f"   updated_at=now(), expires_at=EXCLUDED.expires_at,"
                    f"   version=nodes.version+1"
                    f" RETURNING id, version",
                    params)
            else:
                cur.execute(
                    f"INSERT INTO nodes(label, name, text, properties, embedding"
                    f"{vec_cols}, updated_at, expires_at)"
                    f" VALUES (%s,%s,%s,%s::jsonb,%s::jsonb{vec_vals}, now(), NULL)"
                    f" ON CONFLICT (label, name) DO UPDATE SET"
                    f"   text=EXCLUDED.text, properties=EXCLUDED.properties,"
                    f"   embedding=EXCLUDED.embedding{vec_set},"
                    f"   updated_at=now(), expires_at=NULL,"
                    f"   version=nodes.version+1"
                    f" RETURNING id, version",
                    params)
            row = cur.fetchone()
        return {"id": row["id"], "label": label, "name": name,
                "version": row["version"]}

    def get_node(self, label: str, name: str) -> dict | None:
        with self._c() as cur:
            cur.execute("SELECT * FROM nodes WHERE label=%s AND name=%s", (label, name))
            row = cur.fetchone()
        return self._node(row) if row else None

    def delete_node(self, label: str, name: str) -> bool:
        with self._c() as cur:
            cur.execute("DELETE FROM nodes WHERE label=%s AND name=%s", (label, name))
            return cur.rowcount > 0

    # ── edges ──────────────────────────────────────────────────────────────
    def _record_history(self, cur, label: str, name: str, text: str,
                        props: str, agent: str | None) -> None:
        """Guarda el estado anterior del nodo si el contenido cambia.

        Sin esto, un upsert borraba el pasado: no se podía responder «¿qué
        sabíamos el 5 de noviembre?». Solo registra cuando hay cambio real,
        para que el histórico no se llene de ruido en reescrituras idénticas.
        """
        try:
            cur.execute(
                "INSERT INTO node_history(node_id, label, name, text, properties,"
                " version, replaced_at, replaced_by)"
                " SELECT id, label, name, text, properties, version, now(), %s"
                " FROM nodes WHERE label=%s AND name=%s"
                "   AND (text IS DISTINCT FROM %s"
                "        OR properties IS DISTINCT FROM %s::jsonb)",
                (agent or "anonymous", label, name, text, props))
        except Exception as e:
            # el histórico no puede impedir la escritura (p. ej. si la
            # migración 007 aún no está aplicada en un nodo antiguo)
            print(f"[kb] aviso: histórico no registrado ({e})")

    def history(self, label: str, name: str, limit: int = 20) -> list[dict]:
        """Versiones anteriores de un nodo, de la más reciente a la más vieja."""
        with self._c() as cur:
            cur.execute(
                "SELECT version, text, properties, replaced_at, replaced_by"
                " FROM node_history WHERE label=%s AND name=%s"
                " ORDER BY replaced_at DESC LIMIT %s", (label, name, limit))
            return [dict(r) for r in cur.fetchall()]

    def upsert_edge(self, etype: str, source: int, target: int,
                    properties: dict | None = None) -> int:
        props = json.dumps(properties or {}, ensure_ascii=False)
        with self._c() as cur:
            cur.execute(
                "INSERT INTO edges(type, source, target, properties, created_at)"
                " VALUES (%s,%s,%s,%s::jsonb, now())"
                " ON CONFLICT (type, source, target) DO UPDATE"
                "   SET properties=EXCLUDED.properties"
                " RETURNING id",
                (etype, source, target, props))
            return cur.fetchone()["id"]

    def delete_edge(self, etype: str, source: int, target: int) -> bool:
        with self._c() as cur:
            cur.execute("DELETE FROM edges WHERE type=%s AND source=%s AND target=%s",
                        (etype, source, target))
            return cur.rowcount > 0

    # ── TTL (F2) ───────────────────────────────────────────────────────────
    def cleanup_expired(self) -> int:
        """Borra nodos con expires_at vencido (los edges caen por CASCADE)."""
        with self._c() as cur:
            cur.execute("DELETE FROM nodes WHERE expires_at IS NOT NULL"
                        " AND expires_at < now()")
            return cur.rowcount

    # ── conversaciones (F2) ────────────────────────────────────────────────
    def upsert_conversation(self, session_id: str, resumen: str,
                            lang: str = "es", meta: dict | None = None) -> int:
        m = json.dumps(meta or {}, ensure_ascii=False)
        with self._c() as cur:
            cur.execute(
                "INSERT INTO conversations(session_id, resumen, lang, meta, updated_at)"
                " VALUES (%s,%s,%s,%s::jsonb, now())"
                " ON CONFLICT (session_id) DO UPDATE SET"
                "   resumen=EXCLUDED.resumen, lang=EXCLUDED.lang,"
                "   meta=EXCLUDED.meta, updated_at=now()"
                " RETURNING id",
                (session_id, resumen, lang, m))
            return cur.fetchone()["id"]

    def get_conversation(self, session_id: str) -> dict | None:
        with self._c() as cur:
            cur.execute("SELECT * FROM conversations WHERE session_id=%s",
                        (session_id,))
            row = cur.fetchone()
        if not row:
            return None
        return {"id": row["id"], "session_id": row["session_id"],
                "resumen": row["resumen"], "lang": row["lang"],
                "meta": row["meta"] if isinstance(row["meta"], dict) else
                        json.loads(row["meta"] or "{}"),
                "updated_at": str(row["updated_at"])}

    def delete_conversation(self, session_id: str) -> bool:
        with self._c() as cur:
            cur.execute("DELETE FROM conversations WHERE session_id=%s",
                        (session_id,))
            return cur.rowcount > 0

    # ── tokens por agente + audit (F3) ─────────────────────────────────────
    def register_agent(self, token: str, agent: str) -> None:
        import hashlib
        th = hashlib.sha256(token.encode()).hexdigest()
        with self._c() as cur:
            cur.execute(
                "INSERT INTO agents(token_hash, agent) VALUES (%s,%s)"
                " ON CONFLICT (agent) DO UPDATE SET token_hash=EXCLUDED.token_hash",
                (th, agent))

    def agent_for_token(self, token: str) -> str | None:
        import hashlib
        th = hashlib.sha256(token.encode()).hexdigest()
        with self._c() as cur:
            cur.execute("SELECT agent FROM agents WHERE token_hash=%s", (th,))
            row = cur.fetchone()
        return row["agent"] if row else None

    def audit(self, agent: str, action: str, detail: dict | None = None) -> None:
        d = json.dumps(detail or {}, ensure_ascii=False)
        with self._c() as cur:
            cur.execute(
                "INSERT INTO audit_log(agent, action, detail) VALUES (%s,%s,%s::jsonb)",
                (agent, action, d))

    # ── búsqueda / recorrido ───────────────────────────────────────────────
    def search(self, query: str, limit: int = 10, full: bool = False) -> list[dict]:
        """Búsqueda full-text. Por defecto devuelve un extracto por nodo.

        full=True devuelve el `text` completo (compatibilidad). Por defecto el
        campo `text` lleva un `ts_headline` de ~320 caracteres: un
        /search?limit=8 pasaba de 117 KB a ~3 KB. `text_len` indica el tamaño
        real y `snippet=True` avisa de que `text` es un extracto.
        """
        q = self._reindex_query(query)
        qq = "plainto_tsquery('spanish', %s)"
        rank = where = "tsv" if self.tsv else _fts_expr()
        with self._c() as cur:
            if not self.tsv:
                # fallback: expresión al vuelo (migración 006 no aplicada)
                cur.execute("SET LOCAL enable_seqscan = off")
            if full:
                sql = (f"SELECT id, label, name, text, properties, version,"
                       f" ts_rank({rank}, {qq}) AS rank, length(text) AS text_len,"
                       f" updated_at FROM nodes WHERE {where} @@ {qq}"
                       f" ORDER BY rank DESC, updated_at DESC LIMIT %s")
            else:
                sql = (f"SELECT id, label, name, properties, version,"
                       f" ts_rank({rank}, {qq}) AS rank, length(text) AS text_len,"
                       f" updated_at,"
                       f" ts_headline('spanish', text, {qq},"
                       f" 'StartSel=<mark>,StopSel=</mark>,MaxFragments=2,"
                       f" MaxWords=45,MinWords=12') AS snippet"
                       f" FROM nodes WHERE {where} @@ {qq}"
                       f" ORDER BY rank DESC, updated_at DESC LIMIT %s")
            # la variante con ts_headline lleva un placeholder más (su query)
            cur.execute(sql, (q, q, limit) if full else (q, q, q, limit))
            out = []
            for r in cur.fetchall():
                row = self._node(r)
                row["text_len"] = r["text_len"]
                if not full:
                    # ts_headline marca los terminos con <mark>. Aqui el campo
                    # text es prosa para agentes y para el foro, no HTML.
                    row["text"] = re.sub(r"</?mark>", "", r["snippet"] or "")
                    row["snippet"] = True
                else:
                    row["snippet"] = False
                out.append(row)
            return out

    def neighbors(self, node_id: int, hops: int = 1, limit: int = 50) -> dict:
        sql = """
        WITH RECURSIVE walk(hop, id, path) AS (
          SELECT 0, %s::bigint, ARRAY[%s::bigint]
          UNION ALL
          SELECT w.hop+1,
                 (CASE WHEN e.source=w.id THEN e.target ELSE e.source END),
                 w.path || (CASE WHEN e.source=w.id THEN e.target ELSE e.source END)
          FROM walk w
          JOIN edges e ON e.source=w.id OR e.target=w.id
          WHERE w.hop < %s
            AND NOT (CASE WHEN e.source=w.id THEN e.target ELSE e.source END) = ANY(w.path)
        ),
        rels AS (
          SELECT n.id, n.label, n.name,
                 coalesce(array_agg(DISTINCT e.type)
                          FILTER (WHERE e.type IS NOT NULL), '{}') AS rtypes
          FROM walk w
          JOIN nodes n ON n.id = w.id
          LEFT JOIN edges e ON e.source = w.id OR e.target = w.id
          WHERE w.id <> %s
          GROUP BY n.id, n.label, n.name
        )
        SELECT id, label, name, rtypes FROM rels ORDER BY id LIMIT %s
        """
        with self._c() as cur:
            cur.execute(sql, (node_id, node_id, hops, node_id, limit))
            rows = cur.fetchall()
        return {"node": node_id, "neighbors": [
            {"id": r["id"], "label": r["label"], "name": r["name"],
             "relations": list(r["rtypes"])} for r in rows]}

    def list_nodes(self, label: str | None = None, prefix: str | None = None,
                   limit: int = 100, offset: int = 0) -> list[dict]:
        """Listado paginado (mantenimiento y exploración por parte de agentes).

        Sin esto, consolidar o re-embear exigía acceso directo a la BD: cada
        script de mantenimiento acababa abriendo un túnel al PostgreSQL de
        TrueNAS en vez de usar la API.
        """
        where, params = [], []
        if label:
            where.append("label = %s")
            params.append(label)
        if prefix:
            where.append("name LIKE %s")
            params.append(prefix + "%")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.extend([limit, offset])
        with self._c() as cur:
            cur.execute(
                "SELECT id, label, name, text, properties, version, updated_at,"
                " expires_at, length(text) AS text_len FROM nodes"
                + clause + " ORDER BY updated_at DESC LIMIT %s OFFSET %s", params)
            return [dict(r) for r in cur.fetchall()]

    def audit_window(self, days: int = 7, limit: int = 20000) -> list[dict]:
        """Filas de audit_log de la ventana, para /stats y la calibración."""
        with self._c() as cur:
            cur.execute(
                "SELECT agent, action, detail, created_at FROM audit_log"
                " WHERE created_at > now() - make_interval(days => %s)"
                " ORDER BY created_at DESC LIMIT %s", (days, limit))
            return [dict(r) for r in cur.fetchall()]

    def schema(self) -> dict:
        with self._c() as cur:
            cur.execute("SELECT DISTINCT label FROM nodes ORDER BY label")
            labels = [r["label"] for r in cur.fetchall()]
            cur.execute("SELECT DISTINCT type FROM edges ORDER BY type")
            etypes = [r["type"] for r in cur.fetchall()]
        return {"labels": labels, "edge_types": etypes}

    def counts(self) -> dict:
        with self._c() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM nodes")
            n = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM edges")
            e = cur.fetchone()["c"]
        return {"nodes": n, "edges": e}

    # ── similaridad semántica (F1: pgvector si está, coseno Python si no) ──
    def backfill_embeddings(self) -> int:
        """Recalcula embeddings para nodos que aún no los tienen (idempotente).

        Con pgvector activo rellena `embedding_vec` (los nodos pre-pgvector solo
        tienen el jsonb); sin pgvector rellena el jsonb. Cubre ambos huecos.
        """
        with self._c() as cur:
            if self.pgvector:
                cur.execute("SELECT id, label, name, text FROM nodes"
                            " WHERE embedding_vec IS NULL")
            else:
                cur.execute("SELECT id, label, name, text FROM nodes"
                            " WHERE embedding IS NULL")
            rows = cur.fetchall()
            for r in rows:
                emb = json.dumps(embed(f"{r['label']} {r['name']} {r['text']}"))
                if self.pgvector:
                    cur.execute(
                        "UPDATE nodes SET embedding=%s::jsonb, embedding_vec=%s::vector"
                        " WHERE id=%s", (emb, emb, r["id"]))
                else:
                    cur.execute("UPDATE nodes SET embedding=%s::jsonb WHERE id=%s",
                                (emb, r["id"]))
        return len(rows)

    def similar(self, text: str, limit: int = 10) -> list[dict]:
        """Top-N nodos más parecidos. pgvector HNSW si está activo; si no,
        coseno Python (fail-soft, comportamiento previo)."""
        q = embed(text)
        if self.pgvector:
            with self._c() as cur:
                cur.execute(
                    "SELECT id, label, name, text, properties,"
                    " 1 - (embedding_vec <=> %s::vector) AS score"
                    " FROM nodes WHERE embedding_vec IS NOT NULL"
                    " ORDER BY embedding_vec <=> %s::vector LIMIT %s",
                    (json.dumps(q), json.dumps(q), limit))
                out = []
                for r in cur.fetchall():
                    row = self._node(r)
                    row["score"] = round(float(r["score"]), 4)
                    out.append(row)
                return out
        # fallback: coseno en Python (como antes de pgvector)
        with self._c() as cur:
            cur.execute("SELECT id, label, name, text, properties, embedding"
                        " FROM nodes WHERE embedding IS NOT NULL")
            rows = cur.fetchall()
        scored = []
        for r in rows:
            ev = r["embedding"]
            if isinstance(ev, str):
                try:
                    ev = json.loads(ev)
                except Exception:
                    continue
            if not isinstance(ev, list) or not ev:
                continue
            scored.append((cosine(q, ev), r))
        scored.sort(key=lambda x: x[0], reverse=True)
        out = []
        for sim, r in scored[:limit]:
            row = self._node(r)
            row["score"] = round(sim, 4)
            out.append(row)
        return out

    # ── documentos (migración 008) ─────────────────────────────────────────
    DOC_COLS = ("d.id, d.slug, d.title, d.kind, d.source, d.sha256, d.content_sha,"
                " d.size_bytes, d.pages, d.version, d.prev_sha256, d.tags, d.scopes,"
                " d.properties, d.created_by, d.created_at, d.updated_at")

    def find_document_by(self, sha: str | None = None, content_sha: str | None = None,
                         exclude_slug: str | None = None) -> dict | None:
        """¿Este fichero o este contenido ya está ingerido? (anti-duplicados)"""
        conds, params = [], []
        if sha:
            conds.append("sha256 = %s")
            params.append(sha)
        if content_sha:
            conds.append("content_sha = %s")
            params.append(content_sha)
        if not conds:
            return None
        where = "(" + " OR ".join(conds) + ")"
        if exclude_slug:
            where += " AND slug <> %s"
            params.append(exclude_slug)
        with self._c() as cur:
            cur.execute(
                f"SELECT {self.DOC_COLS},"
                f" (SELECT count(*) FROM document_chunks c"
                f"   WHERE c.document_id = d.id) AS chunks"
                f" FROM documents d WHERE {where} ORDER BY d.id LIMIT 1", params)
            r = cur.fetchone()
            return self._doc_row(r) if r else None

    def upsert_document(self, doc: dict, chunks: list[dict],
                        agent: str | None = None) -> dict:
        """Alta o reingesta de un documento y sus fragmentos (transaccional).

        Reglas anti-duplicado (no se duplica información):
          - mismo slug + mismo sha256                → no-op (`unchanged`).
          - mismo sha256 u mismo content_sha que OTRO
            documento (fichero renombrado o mismo texto
            en otro formato)                          → no se crea nada; `duplicate_of`.
          - mismo slug + contenido distinto           → version+1, prev_sha256 y
            reemplazo total de los chunks (actualización).
        """
        tags = list(doc.get("tags") or [])
        scopes = list(doc.get("scopes") or ["*"])
        props = json.dumps(doc.get("properties") or {}, ensure_ascii=False)
        content_sha = doc.get("content_sha") or None
        with self._c() as cur:
            cur.execute("SELECT id, sha256, version FROM documents"
                        " WHERE slug=%s FOR UPDATE", (doc["slug"],))
            row = cur.fetchone()
            if row and row["sha256"] == doc["sha256"]:
                cur.execute("SELECT count(*) AS c FROM document_chunks"
                            " WHERE document_id=%s", (row["id"],))
                n = cur.fetchone()["c"]
                return {"id": row["id"], "slug": doc["slug"],
                        "version": row["version"], "chunks": n,
                        "existed": True, "unchanged": True,
                        "sha256": doc["sha256"]}
            # ¿el fichero o su texto ya están ingeridos con otro slug?
            cur.execute(
                "SELECT id, slug, version FROM documents"
                " WHERE (sha256=%s OR (content_sha IS NOT NULL AND content_sha=%s))"
                "   AND slug<>%s ORDER BY id LIMIT 1",
                (doc["sha256"], content_sha, doc["slug"]))
            dup = cur.fetchone()
            if dup is not None:
                return {"id": dup["id"], "slug": doc["slug"],
                        "duplicate_of": dup["slug"], "version": dup["version"],
                        "chunks": 0, "existed": True, "unchanged": True,
                        "sha256": doc["sha256"]}
            if row:
                doc_id, version = row["id"], int(row["version"]) + 1
                cur.execute(
                    "UPDATE documents SET title=%s, kind=%s, source=%s, sha256=%s,"
                    " content_sha=%s, size_bytes=%s, pages=%s, version=%s,"
                    " prev_sha256=%s, tags=%s, scopes=%s, properties=%s::jsonb,"
                    " updated_at=now() WHERE id=%s",
                    (doc["title"], doc["kind"], doc.get("source"), doc["sha256"],
                     content_sha, doc.get("size_bytes"), doc.get("pages"), version,
                     row["sha256"], tags, scopes, props, doc_id))
                cur.execute("DELETE FROM document_chunks WHERE document_id=%s",
                            (doc_id,))
            else:
                cur.execute(
                    "INSERT INTO documents(slug, title, kind, source, sha256,"
                    " content_sha, size_bytes, pages, tags, scopes, properties,"
                    " created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)"
                    " RETURNING id",
                    (doc["slug"], doc["title"], doc["kind"], doc.get("source"),
                     doc["sha256"], content_sha, doc.get("size_bytes"),
                     doc.get("pages"), tags, scopes, props, agent))
                doc_id = cur.fetchone()["id"]
                version = 1
            for c in chunks:
                text = c.get("text") or ""
                emb = c.get("embedding")
                with_vec = bool(self.doc_pgvector and emb)
                cols = "document_id, seq, page_from, page_to, section, text, chars"
                vals = ["%s"] * 7
                params: list = [doc_id, int(c["seq"]), c.get("page_from"),
                                c.get("page_to"), c.get("section"), text, len(text)]
                if with_vec:
                    cols += ", embedding_vec"
                    vals.append("%s::vector")
                    params.append(json.dumps(emb))
                elif emb:
                    cols += ", embedding"
                    vals.append("%s::jsonb")
                    params.append(json.dumps(emb))
                cur.execute(
                    f"INSERT INTO document_chunks({cols}) VALUES ({','.join(vals)})",
                    params)
        return {"id": doc_id, "slug": doc["slug"], "version": version,
                "chunks": len(chunks), "existed": bool(row), "unchanged": False,
                "sha256": doc["sha256"]}

    @staticmethod
    def _doc_row(row: dict) -> dict:
        out = dict(row)
        props = out.get("properties") or {}
        if isinstance(props, str):
            try:
                props = json.loads(props)
            except Exception:
                props = {}
        out["properties"] = props
        for k in ("created_at", "updated_at"):
            if out.get(k) is not None:
                out[k] = str(out[k])
        return out

    def list_documents(self, tag: str | None = None, q: str | None = None,
                       limit: int = 100, offset: int = 0) -> list[dict]:
        where, params = [], []
        if tag:
            where.append("d.tags && ARRAY[%s]::text[]")
            params.append(tag)
        if q:
            where.append("(d.title ILIKE %s OR d.slug ILIKE %s)")
            params.extend([f"%{q}%", f"%{q}%"])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.extend([limit, offset])
        with self._c() as cur:
            cur.execute(
                f"SELECT {self.DOC_COLS},"
                f" (SELECT count(*) FROM document_chunks c"
                f"   WHERE c.document_id = d.id) AS chunks"
                f" FROM documents d{clause}"
                f" ORDER BY d.updated_at DESC LIMIT %s OFFSET %s", params)
            return [self._doc_row(r) for r in cur.fetchall()]

    def get_document(self, slug: str) -> dict | None:
        with self._c() as cur:
            cur.execute(
                f"SELECT {self.DOC_COLS},"
                f" (SELECT count(*) FROM document_chunks c"
                f"   WHERE c.document_id = d.id) AS chunks"
                f" FROM documents d WHERE d.slug = %s", (slug,))
            row = cur.fetchone()
            if not row:
                return None
            out = self._doc_row(row)
            cur.execute(
                "SELECT section, min(seq) AS seq_from, max(seq) AS seq_to,"
                " min(page_from) AS page_from, max(page_to) AS page_to,"
                " count(*) AS chunks, min(id) AS first_chunk_id"
                " FROM document_chunks WHERE document_id=%s"
                " GROUP BY section ORDER BY min(seq)", (row["id"],))
            out["secciones"] = [dict(r) for r in cur.fetchall()]
        return out

    def doc_read(self, slug: str, chunk: int | None = None, offset: int = 0,
                 limit: int = 20) -> dict | None:
        with self._c() as cur:
            cur.execute("SELECT id, slug, title, kind, version, pages"
                        " FROM documents WHERE slug=%s", (slug,))
            d = cur.fetchone()
            if not d:
                return None
            if chunk is not None:
                cur.execute("SELECT id, seq, page_from, page_to, section, chars, text"
                            " FROM document_chunks WHERE id=%s AND document_id=%s",
                            (int(chunk), d["id"]))
                r = cur.fetchone()
                if not r:
                    return None
                return {**dict(d), "chunk": dict(r)}
            cur.execute("SELECT count(*) AS c FROM document_chunks"
                        " WHERE document_id=%s", (d["id"],))
            total = cur.fetchone()["c"]
            cur.execute("SELECT id, seq, page_from, page_to, section, chars, text"
                        " FROM document_chunks WHERE document_id=%s"
                        " ORDER BY seq LIMIT %s OFFSET %s",
                        (d["id"], limit, offset))
            return {**dict(d), "total_chunks": total, "offset": offset,
                    "limit": limit,
                    "chunks": [dict(r) for r in cur.fetchall()]}

    def delete_document(self, slug: str) -> bool:
        with self._c() as cur:
            cur.execute("DELETE FROM documents WHERE slug=%s", (slug,))
            return cur.rowcount > 0

    @staticmethod
    def _doc_or_tsquery(query: str) -> str | None:
        """OR de términos con prefijo. Una pregunta larga en lenguaje natural
        da 0 resultados con plainto_tsquery (AND de todo); como red de
        seguridad, OR de las palabras significativas."""
        stop = {"para", "como", "sobre", "entre", "cuando", "donde", "desde",
                "hasta", "todos", "todas", "este", "esta", "esto", "estos",
                "estas", "tiene", "pueden", "puede", "debe", "deben", "será",
                "sera", "está", "cual", "cuales", "quien", "quienes", "segun",
                "según", "otro", "otra", "unos", "unas", "cada", "hace"}
        words = re.findall(r"[a-záéíóúüñ0-9]{4,}", (query or "").lower())
        words = [w for w in dict.fromkeys(words) if w not in stop][:12]
        if not words:
            return None
        return " | ".join(w + ":*" for w in words)

    def doc_fts(self, query: str, limit: int = 10, doc: str | None = None,
                tags: list[str] | None = None) -> list[dict]:
        """FTS español sobre document_chunks (AND primero; OR de reserva)."""
        q = self._reindex_query(query)

        def _run(tsq_fn: str, tsq_text: str) -> list[dict]:
            params: list = [tsq_text]
            where = ["c.tsv @@ qq.t"]
            if doc:
                where.append("d.slug = %s")
                params.append(doc)
            if tags:
                where.append("d.tags && %s::text[]")
                params.append(list(tags))
            params.append(limit)
            sql = ("WITH qq AS (SELECT " + tsq_fn + " AS t)"
                   " SELECT c.id AS chunk_id, c.document_id, c.seq, c.page_from,"
                   " c.page_to, c.section, c.chars, c.text, d.slug, d.title,"
                   " d.kind, d.version, ts_rank(c.tsv, qq.t) AS rank"
                   " FROM document_chunks c JOIN documents d ON d.id = c.document_id"
                   " CROSS JOIN qq WHERE " + " AND ".join(where) +
                   " ORDER BY rank DESC, c.document_id, c.seq LIMIT %s")
            with self._c() as cur:
                cur.execute(sql, params)
                return [dict(r) for r in cur.fetchall()]

        try:
            rows = _run("plainto_tsquery('spanish', %s)", q)
        except Exception as e:
            print(f"[kb] doc_fts: consulta AND falló ({e})")
            rows = []
        if rows:
            return rows
        orq = self._doc_or_tsquery(query)
        if not orq:
            return []
        try:
            return _run("to_tsquery('spanish', %s)", orq)
        except Exception as e:
            print(f"[kb] doc_fts: consulta OR falló ({e})")
            return []

    def doc_similar(self, qvec: list[float], limit: int = 10,
                    doc: str | None = None, tags: list[str] | None = None) -> list[dict]:
        """Top-N fragmentos por coseno: pgvector HNSW si está; si no, Python."""
        where, params = [], []
        if doc:
            where.append("d.slug = %s")
            params.append(doc)
        if tags:
            where.append("d.tags && %s::text[]")
            params.append(list(tags))
        extra = (" AND " + " AND ".join(where)) if where else ""
        base_cols = ("c.id AS chunk_id, c.document_id, c.seq, c.page_from, c.page_to,"
                     " c.section, c.chars, c.text, d.slug, d.title, d.kind, d.version")
        if self.doc_pgvector:
            with self._c() as cur:
                cur.execute(
                    f"SELECT {base_cols}, 1 - (c.embedding_vec <=> %s::vector) AS score"
                    f" FROM document_chunks c JOIN documents d ON d.id = c.document_id"
                    f" WHERE c.embedding_vec IS NOT NULL{extra}"
                    f" ORDER BY c.embedding_vec <=> %s::vector LIMIT %s",
                    [json.dumps(qvec)] + params + [json.dumps(qvec), limit])
                out = [dict(r) for r in cur.fetchall()]
                for r in out:
                    r["score"] = round(float(r["score"]), 4)
                return out
        with self._c() as cur:
            cur.execute(
                f"SELECT {base_cols}, c.embedding"
                f" FROM document_chunks c JOIN documents d ON d.id = c.document_id"
                f" WHERE c.embedding IS NOT NULL{extra}", params)
            rows = cur.fetchall()
        scored = []
        for r in rows:
            ev = r["embedding"]
            if isinstance(ev, str):
                try:
                    ev = json.loads(ev)
                except Exception:
                    continue
            if not isinstance(ev, list) or not ev:
                continue
            scored.append((cosine(qvec, ev),
                           {k: v for k, v in r.items() if k != "embedding"}))
        scored.sort(key=lambda x: x[0], reverse=True)
        out = []
        for sim, r in scored[:limit]:
            r = dict(r)
            r["score"] = round(sim, 4)
            out.append(r)
        return out

    # ── helpers ────────────────────────────────────────────────────────────
    @staticmethod
    def _reindex_query(q: str) -> str:
        return " ".join(q.split())

    @staticmethod
    def _node(row: dict) -> dict:
        props = row.get("properties") or {}
        if isinstance(props, str):
            try:
                props = json.loads(props)
            except Exception:
                props = {}
        out = {"id": row["id"], "label": row["label"], "name": row["name"],
               "text": row.get("text", ""), "properties": props}
        if "version" in row:
            out["version"] = row["version"]
        return out

    def close(self):
        self.pool.close()
