"""
agent-mesh — migraciones versionadas del schema.

F0 del spec 02. Sin esto, cada mejora posterior (pgvector, TTL, versionado,
audit) tendría que tocar el schema a ciegas en el arranque. Con esto los
cambios se aplican en orden, una sola vez, y quedan registrados en la tabla
`schema_migrations` (idempotente, transaccional por migración).

Cada migración es {"id": int, "name": str, "run": callable(conn)}.
`run` recibe una conexión psycopg con la transacción ya abierta; si lanza
excepción, esa migración se revierte y el arranque falla (no se corrompe
nada). Las migraciones con comportamiento condicional (ej. pgvector cuando
la extensión no está instalada) marcan `skipped` en vez de fallar.
"""

from __future__ import annotations

import json

# ── migración 001: baseline (schema original del MVP) ─────────────────────
def _baseline(conn) -> None:
    for stmt in [
        """
        CREATE TABLE IF NOT EXISTS nodes(
          id          bigserial PRIMARY KEY,
          label       text NOT NULL,
          name        text NOT NULL,
          text        text NOT NULL DEFAULT '',
          properties  jsonb NOT NULL DEFAULT '{}'::jsonb,
          embedding   jsonb,
          updated_at  timestamptz NOT NULL DEFAULT now(),
          UNIQUE(label, name)
        )
        """,
        "ALTER TABLE nodes ADD COLUMN IF NOT EXISTS embedding jsonb",
        """
        CREATE TABLE IF NOT EXISTS edges(
          id          bigserial PRIMARY KEY,
          type        text NOT NULL,
          source      bigint NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
          target      bigint NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
          properties  jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at  timestamptz NOT NULL DEFAULT now(),
          UNIQUE(type, source, target)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source)",
        "CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target)",
        """
        CREATE INDEX IF NOT EXISTS idx_nodes_fts ON nodes
          USING GIN (to_tsvector('spanish',
            coalesce(label,'')||' '||coalesce(name,'')||' '||coalesce(text,'')))
        """,
    ]:
        conn.execute(stmt)

# ── migración 002: pgvector (HNSW) — fail-soft ─────────────────────────────
# Si la extensión `vector` no está disponible (TrueNAS sin postgresql-pgvector),
# la migración se marca como skipped y el servicio sigue con el coseno Python.
def _pgvector(conn) -> None:
    row = conn.execute(
        "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"
    ).fetchone()
    if not row:
        raise _SkipMigration("extensión pgvector no disponible — coseno Python sigue activo")
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    # columna nativa + índice HNSW (misma dimensión 192 que los embeddings actuales)
    conn.execute(
        "ALTER TABLE nodes ADD COLUMN IF NOT EXISTS embedding_vec vector(192)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_nodes_embedding_vec "
        "ON nodes USING hnsw (embedding_vec vector_cosine_ops)"
    )

# ── migración 003: TTL + resumen de conversaciones (F2) ────────────────────
def _ttl_conversations(conn) -> None:
    conn.execute(
        "ALTER TABLE nodes ADD COLUMN IF NOT EXISTS expires_at timestamptz"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_nodes_expires_at ON nodes(expires_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conversations(
          id          bigserial PRIMARY KEY,
          session_id  text NOT NULL UNIQUE,
          resumen     text NOT NULL DEFAULT '',
          lang        text NOT NULL DEFAULT 'es',
          meta        jsonb NOT NULL DEFAULT '{}'::jsonb,
          updated_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )

# ── migración 004: tokens por agente + audit (F3) ──────────────────────────
def _tokens_audit(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agents(
          token_hash  text PRIMARY KEY,
          agent       text NOT NULL UNIQUE,
          created_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_log(
          id          bigserial PRIMARY KEY,
          agent       text NOT NULL,
          action      text NOT NULL,
          detail      jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at)")

# ── migración 005: optimistic locking (F5) ─────────────────────────────────
def _optimistic_locking(conn) -> None:
    conn.execute(
        "ALTER TABLE nodes ADD COLUMN IF NOT EXISTS version bigint NOT NULL DEFAULT 1"
    )

# ── migración 006: tsvector almacenado (FTS rápida) ───────────────────────
# Antes el tsvector se recalculaba dos veces por fila (filtro y rank). Con ~344
# coincidencias de ~2 KB cada una eran ~820 ms solo de to_tsvector repetido.
# Como columna generada baja el mismo trabajo a ~20 ms (medido 2026-11-04).
# El índice de expresión antiguo sobra: dos GIN del mismo contenido solo
# encarecen cada escritura.
_FTS_SOURCE = ("coalesce(label,'')||' '||coalesce(name,'')||' '||coalesce(text,'')")

def _fts_stored(conn) -> None:
    # Fail-soft: ALTER TABLE y DROP INDEX exigen ser dueño de la tabla. El rol
    # de la app (kb) no lo es en TrueNAS (dueño: dev), así que sin privilegios
    # esta migración se marca skipped y store.search() sigue con la expresión
    # al vuelo. No debe tumbar el arranque por una optimización.
    try:
        conn.execute(
            "ALTER TABLE nodes ADD COLUMN IF NOT EXISTS tsv tsvector "
            "GENERATED ALWAYS AS (to_tsvector('spanish'::regconfig, "
            + _FTS_SOURCE + ")) STORED"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_nodes_tsv ON nodes USING GIN (tsv)")
        conn.execute("DROP INDEX IF EXISTS idx_nodes_fts")
    except Exception as e:
        raise _SkipMigration(f"sin privilegios para tsv almacenado: {e}") from e

class _SkipMigration(Exception):
    """Migración no aplicable en este entorno (se registra como skipped)."""

def _node_history(conn) -> None:
    """Histórico de versiones por nodo (event-sourcing mínimo).

    Cada upsert que cambia texto o propiedades deja aquí el estado ANTERIOR.
    Permite responder «¿qué sabíamos el día X?» sin reconstruir nada, que es
    la misma regla que se aplica a las cifras enviadas a un empleado.
    Fail-soft: sin privilegios se marca skipped y el servicio sigue vivo
    (el histórico simplemente no se registra).
    """
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS node_history("
            " id bigserial PRIMARY KEY,"
            " node_id bigint NOT NULL,"
            " label text NOT NULL,"
            " name text NOT NULL,"
            " text text,"
            " properties jsonb,"
            " version bigint,"
            " replaced_at timestamptz NOT NULL DEFAULT now(),"
            " replaced_by text)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_node_history_node"
            " ON node_history(node_id, replaced_at DESC)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_node_history_name"
            " ON node_history(label, name, replaced_at DESC)")
    except Exception as e:
        raise _SkipMigration(f"sin privilegios para node_history: {e}") from e


def _documents_chunks(conn) -> None:
    """Documentos completos: tabla propia + fragmentos con FTS y vector 768.

    Por qué NO van al grafo: un PDF de 200 páginas son ~150-1.000 fragmentos;
    meterlos como nodos contaminaría /stats, el enricher y el consolidador.
    Aquí viven en tablas propias con su propio FTS español y su propio vector
    (768 = nomic-embed-text), sin tocar nodes.embedding_vec (192).
    Fail-soft: sin privilegios de creación se marca skipped y /doc* responde 503.
    """
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS documents(
              id          bigserial PRIMARY KEY,
              slug        text NOT NULL UNIQUE,
              title       text NOT NULL,
              kind        text NOT NULL,
              source      text,
              sha256      char(64) NOT NULL,
              content_sha char(64),
              size_bytes  bigint,
              pages       int,
              version     int NOT NULL DEFAULT 1,
              prev_sha256 char(64),
              tags        text[] NOT NULL DEFAULT '{}',
              scopes      text[] NOT NULL DEFAULT '{*}',
              properties  jsonb NOT NULL DEFAULT '{}'::jsonb,
              created_by  text,
              created_at  timestamptz NOT NULL DEFAULT now(),
              updated_at  timestamptz NOT NULL DEFAULT now()
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS document_chunks(
              id          bigserial PRIMARY KEY,
              document_id bigint NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
              seq         int NOT NULL,
              page_from   int,
              page_to     int,
              section     text,
              text        text NOT NULL,
              chars       int,
              embedding   jsonb,
              tsv         tsvector GENERATED ALWAYS AS (
                            to_tsvector('spanish'::regconfig,
                              coalesce(section,'')||' '||coalesce(text,''))) STORED,
              UNIQUE(document_id, seq)
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_chunks_doc"
                     " ON document_chunks(document_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_chunks_tsv"
                     " ON document_chunks USING GIN (tsv)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_tags"
                     " ON documents USING GIN (tags)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_sha"
                     " ON documents(sha256)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_content_sha"
                     " ON documents(content_sha)")
        # vector(768) solo si pgvector ya está instalada (la crea la 002). Sin
        # ella queda el coseno en Python sobre embedding jsonb.
        if conn.execute("SELECT 1 FROM pg_extension WHERE extname='vector'").fetchone():
            conn.execute("ALTER TABLE document_chunks"
                         " ADD COLUMN IF NOT EXISTS embedding_vec vector(768)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_chunks_emb"
                         " ON document_chunks USING hnsw (embedding_vec vector_cosine_ops)")
    except Exception as e:
        raise _SkipMigration(f"sin privilegios para documents/document_chunks: {e}") from e


MIGRATIONS = [
    {"id": 1, "name": "baseline", "run": _baseline},
    {"id": 2, "name": "pgvector_hnsw", "run": _pgvector},
    {"id": 3, "name": "ttl_conversations", "run": _ttl_conversations},
    {"id": 4, "name": "tokens_audit", "run": _tokens_audit},
    {"id": 5, "name": "optimistic_locking", "run": _optimistic_locking},
    {"id": 6, "name": "fts_stored_tsvector", "run": _fts_stored},
    {"id": 7, "name": "node_history", "run": _node_history},
    {"id": 8, "name": "documents_chunks", "run": _documents_chunks},
]

def apply_migrations(pool) -> dict:
    """Aplica las migraciones pendientes en orden. Idempotente.

    Devuelve {"applied": [nombres], "skipped": [nombres]} del arranque.
    """
    applied, skipped = [], []
    with pool.connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations(
              id          int PRIMARY KEY,
              name        text NOT NULL,
              status      text NOT NULL DEFAULT 'applied',  -- applied|skipped
              applied_at  timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        done = {r["id"]: r for r in conn.execute(
            "SELECT id, name, status FROM schema_migrations").fetchall()}
        for m in sorted(MIGRATIONS, key=lambda x: x["id"]):
            if m["id"] in done:
                continue
            try:
                m["run"](conn)
                status = "applied"
                applied.append(m["name"])
            except Exception as e:
                # Un fallo dentro de la migración deja la transacción abortada:
                # hay que revertirla ANTES de registrar el estado, o el propio
                # INSERT de schema_migrations falla en cascada.
                conn.rollback()
                if not isinstance(e, _SkipMigration):
                    raise
                status = "skipped"
                skipped.append(m["name"])
                print(f"[kb] ⚠️ migración {m['id']} ({m['name']}) skipped: {e}")
            conn.execute(
                "INSERT INTO schema_migrations(id, name, status) VALUES (%s, %s, %s)",
                (m["id"], m["name"], status),
            )
            conn.commit()
    return {"applied": applied, "skipped": skipped}

def pgvector_active(pool) -> bool:
    """True si la columna vector(192) nativa existe (migración 002 aplicada)."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'nodes' AND column_name = 'embedding_vec'
            """
        ).fetchone()
    return bool(row)

def json_dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False)
