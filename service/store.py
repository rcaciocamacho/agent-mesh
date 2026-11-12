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
        print(f"[kb] pgvector activo: {self.pgvector} · tsv almacenado: {self.tsv}")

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
