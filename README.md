# 🕸️ Agent-Mesh

> Biblioteca de **conocimiento viva y compartida** para los agentes del homelab (Hermes local,
> Hermes rack, **Mako**, JARVIS). Independientemente de con quién hables, la información de la
> que se nutren es **exactamente la misma**: una sola fuente de verdad en forma de grafo.
>
> *Los nombres de los agentes que aparecen en este README son los de **nuestro** montaje
> (casa + rack) y van **como ejemplo**: Agent-Mesh es **agnóstico** — funciona con cualquier
> conjunto de agentes que compartan el mismo grafo.*

## ✨ Características
- **Knowledge graph compartido** vía un servicio HTTP único (nodos + edges semánticos).
- **Full-text search** (FTS de PostgreSQL) para acceso rápido al conocimiento.
- **Recorridos de grafo** (`WITH RECURSIVE`) → "¿qué conecta A con B?", vecinos a N saltos.
- **PostgreSQL en TrueNAS** como motor (nativo de red, gestiona concurrencia, backups).
- **Redis** como capa de coordinación: avisa a todos los agentes cuando el conocimiento cambia.
- **Fase 2**: similaridad semántica con `pgvector` (embeddings).

## 🏗️ Arquitectura
```
                ┌─────────────────────────-─┐
 Hermes local ─►│        agent-mesh         │
 Hermes rack ──►│  Servicio HTTP (Docker)   │──► PostgreSQL (TrueNAS)
 OpenClaw -────►│  FastAPI :8084            │     nodos/edges/jsonb/FTS
 JARVIS Hermes ►│  Auth: Bearer KB_TOKEN    │
                └───────────┬─────────────-─┘
                            │ pub/sub "kb:changes"
                            ▼
                     Redis (bus del homelab)
```

## 📋 Requisitos
| Componente | Detalle |
|---|---|
| PostgreSQL 16+ | En TrueNAS (motor del grafo) |
| Redis | Bus de coordinación (opcional) |
| Docker | Para el servicio en el rack |

## 🚀 Instalación
1. `cp .env.example .env` y rellena `KB_DSN`, `KB_TOKEN`, `KB_REDIS_URL` (Postgres de TrueNAS).
2. Crear la BD/usuario en TrueNAS (o usar una existente): bd `agentmesh`, usuario con permiso.
3. En el rack: `docker compose up -d --build` (servicio en `:8084`).
4. **Semilla** (primera carga de conocimiento): `python scripts/seed.py --base http://<rack>:8084`
   → ingiere MEMORY.md + USER.md + skills como nodos/edges.

## 🔌 API
| Método | Ruta | Descripción |
|---|---|---|
| GET | `/health` | Estado + conteo nodos/edges |
| GET | `/schema` | Labels + edge types actuales |
| PUT | `/n/{label}/{name}` | Upsert nodo `{text, properties}` |
| DELETE | `/n/{label}/{name}` | Borrar nodo (y edges) |
| PUT | `/e/{type}` | Upsert edge `{source, target, properties}` |
| GET | `/search?q=` | Búsqueda full-text |
| POST | `/graph?node=&hops=` | Vecinos / recorrido del grafo |
| POST | `/ask` | **Recuperación con citas** (fts+vector+grafo, sin LLM) |
| GET | `/stats?days=` | **¿Se usa la KB?** lecturas, escrituras, atribución, latencias |
| POST | `/mcp` | **MCP por HTTP**: las mismas herramientas, sin instalar nada |
| GET | `/history/{label}/{name}` | **Versiones anteriores** de un nodo |
| GET | `/nodes?label=&prefix=` | Listado paginado (mantenimiento) |

Auth: `Authorization: Bearer $KB_TOKEN` (si está configurado).

## 📁 Estructura
```
agent-mesh/
├── service/          → FastAPI + store PostgreSQL (imagen Docker)
├── client/           → librería Python (stdlib puro) para los agentes
├── scripts/seed.py   → ingesta inicial (memoria + skills)
├── skills/           → skill de Hermes para leer/escribir la KB
├── docker-compose.yml
└── .env.example
```

## Artículo

Cómo nació y qué resuelve agent-mesh, explicado de corrido:

**[agent-mesh: de codebase-memory a biblioteca compartida](https://raicesbinarias.es/articulos/agent-mesh-de-codebase-memory-a-biblioteca-compartida/)**

Publicado en [raicesbinarias.es](https://raicesbinarias.es/).

---

## 📄 Licencia
MIT — uso personal homelab.

## 🔭 Capacidades nuevas (rama `feat/siguiente-nivel`)

- **Telemetría de lecturas**: cada `/search`, `/ask`, `/graph`, `/similar` deja
  rastro en `audit_log` (`read.*`) con agente, consulta, nº de resultados y
  latencia. Sin esto no se podía afirmar que la KB se usara.
- **`/ask` con citas**: fusión RRF de FTS + vector + vecinos a 1 salto.
  **No llama a ningún modelo**: devuelve pasajes con `node_id` para que el
  agente que pregunta cite la fuente.
- **Histórico por nodo** (migración 007, `node_history`): cada cambio guarda el
  estado anterior. Responde «¿qué sabíamos el día X?».
- **Ámbitos por token** (`KB_TOKENS` con `scopes`): un nodo puede declarar
  `properties.sensitivity` (`public|interno|secreto`) y un token limitado no lo
  ve. El grafo es el mapa de la red; esto lo deja de regalar entero.
- **Catálogo de tipos de arista** (`KB_STRICT_EDGES=1` para rechazar los no
  catalogados).
- **Embeddings conmutables** (`KB_EMBEDDER=hash|ollama`): pasar a un modelo
  real en la LAN no toca a los clientes. `scripts/reembed.py` recalcula y
  compara antes/después.
- **Servidor MCP** (`scripts/mcp_server.py`): la KB como herramientas MCP para
  cualquier agente.
- **`scripts/tidy_episodic.py`**: consolida duplicados de memoria episódica y
  les pone caducidad (dry-run por defecto).

### Variables de entorno nuevas

| Variable | Por defecto | Para qué |
|---|---|---|
| `KB_ALLOW_LEGACY` | `1` | `0` retira el token único compartido |
| `KB_STRICT_EDGES` | `0` | `1` rechaza tipos de arista fuera del catálogo |
| `KB_EMBEDDER` | `hash` | `ollama` para embeddings reales en la LAN |
| `KB_EMBED_URL` / `KB_EMBED_MODEL` | `http://127.0.0.1:11434` / `bge-m3` | endpoint y modelo |
| `KB_STORE_JSONB` | `1` | `0` deja de duplicar el embedding en jsonb con pgvector |

### Pruebas

```bash
docker compose --profile dev up -d postgres          # PostgreSQL desechable
docker run --rm --network host -v "$PWD":/app -w /app -e PYTHONPATH=/app/service \
  python:3.12-slim sh -c "pip -q install fastapi httpx pytest 'psycopg[binary]' psycopg-pool redis && python -m pytest tests -q"
```

10 pruebas cubren telemetría, ámbitos, histórico, `/ask` y tipos de arista.

### Conectar por MCP

`scripts/mcp_server.py` expone la KB como herramientas MCP (stdio, sin
dependencias). Verificación con datos reales: `scripts/mcp_probe.sh`.
Detalle de configuración por host: `docs/spec-siguiente-nivel.md` §6.
