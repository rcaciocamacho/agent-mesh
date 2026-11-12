# Spec — agent-mesh, siguiente nivel (rama `feat/siguiente-nivel`)

> Fecha: 2026-11-12 · Autor: s23 (Charlie Queen) · Rama: `feat/siguiente-nivel`
> Base: diagnóstico medido sobre el grafo real (1.453 nodos / 7.980 aristas).

## 1. Contexto y objetivo

El grafo funciona, pero no se podía demostrar que **sirviera**: `audit_log` solo
registraba escrituras. El diagnóstico dejó cinco hechos incómodos:

| Hecho medido | Valor |
|---|---|
| Nodos `Memoria` sobre el total | 836 / 1.453 (58%) |
| Memorias con fecha en el nombre | 607, con hasta 15 copias del mismo hilo |
| Nodos con TTL (`expires_at`) | **0** |
| Conversaciones guardadas | **0** |
| Escrituras con token `legacy` (7 días) | 4.326 de 5.173 (84%) |
| `RELACIONADO_CON` sobre el total de aristas | 5.036 / 7.980 (63%) |

Objetivo de esta rama: hacer el sistema **medible, atribuible y sostenible**
sin romper a ningún cliente existente.

## 2. Qué se implementa

### 2.1 Telemetría de lecturas (`service/telemetry.py`)
`read.search`, `read.similar`, `read.graph`, `read.ask`, `read.stats`,
`read.history` con agente, consulta recortada a 200 caracteres, nº de resultados
y latencia en ms. La telemetría es **best-effort**: si falla el `audit`, la
lectura sigue y solo se avisa por stdout.

`GET /stats?days=N` agrega: lecturas/escrituras, reparto por acción y agente,
cuota del token `legacy`, top consultas, p50/p95 y un veredicto en una línea.

### 2.2 Recuperación con citas (`service/ask.py`)
`POST /ask` fusiona tres vías por **Reciprocal Rank Fusion** (léxica + vectorial
+ vecinos a 1 salto). Devuelve pasajes con `node_id`, `why` y `snippet`.
**Decisión:** no llama a ningún modelo. La síntesis la hace el agente que
pregunta; el servicio garantiza trazabilidad, no redacción. Coherente con
«nada de la LAN sale a IA externa» y evita duplicar el LLM del agente.

### 2.3 Histórico por nodo (migración 007)
Tabla `node_history`; en cada `upsert_node` se guarda el estado **anterior**
solo si cambia `text` o `properties`. `GET /history/{label}/{name}` lo expone.
Fail-soft: sin privilegios la migración queda `skipped` y el servicio arranca.

### 2.4 Ámbitos de sensibilidad (`service/policy.py`)
`KB_TOKENS` acepta el formato clásico `{"agente": "token"}` y el nuevo
`{"agente": {"token": "...", "scopes": ["public","interno"]}}`.
Un nodo declara `properties.sensitivity` (`public|interno|secreto`, por defecto
`interno`); las lecturas filtran por ámbito. El token `legacy` conserva todos
los ámbitos para no romper nada; `KB_ALLOW_LEGACY=0` lo retira.

### 2.5 Catálogo de tipos de arista
Diez tipos declarados. En modo tolerante (por defecto) un tipo desconocido se
acepta con aviso; con `KB_STRICT_EDGES=1` se rechaza con 422.

### 2.6 Embeddings conmutables y menos almacenamiento
`KB_EMBEDDER=hash|ollama` con `KB_EMBED_URL`/`KB_EMBED_MODEL` (por defecto
`bge-m3` en la LAN). Fallback automático a hash si el modelo no responde.
Con pgvector activo se deja de duplicar el vector en `embedding` (jsonb) salvo
`KB_STORE_JSONB=1`.

### 2.7 Servidor MCP y mantenimiento
`scripts/mcp_server.py` expone `kb_search`, `kb_ask`, `kb_graph`, `kb_upsert`,
`kb_list`, `kb_stats` por stdio. `scripts/tidy_episodic.py` consolida
duplicados de memoria episódica y aplica TTL (dry-run por defecto, nunca borra).
`scripts/reembed.py` recalcula embeddings comparando antes/después.

## 3. Compatibilidad

Todos los cambios son aditivos: endpoints nuevos, campos opcionales en el body
(`ttl_seconds`, `if_match`, `agent` se rellena del token) y variables de entorno
con valores por defecto que reproducen el comportamiento anterior. El cliente
`client/client.py` gana `ask`, `stats`, `history`, `list_nodes` y los parámetros
`ttl_seconds`/`if_match`.

## 4. Criterios de aceptación (verificados)

- [x] `pytest` en verde (10 pruebas) contra PostgreSQL real desechable.
- [x] `/stats` registra `read.search` y devuelve p50/p95.
- [x] Nodo `secreto` invisible para un token con ámbitos `public,interno`.
- [x] `/history` devuelve la versión anterior y **no** se llena con reescrituras idénticas.
- [x] `/ask` devuelve pasajes con `node_id` y `answer: null`.
- [x] Tipo de arista catalogado aceptado; desconocido aceptado con aviso.
- [x] MCP: `initialize` + `tools/list` (6) + `tools/call kb_stats` reales.
- [x] 401 sin token; 422 sin `question` en `/ask`.

## 5. Lo que queda fuera (y por qué)

- **Re-tipado de las 5.036 aristas `RELACIONADO_CON`**: es trabajo de datos, no
  de código; requiere criterio por dominio. El catálogo ya lo permite.
- **Consolidación real del grafo de producción**: `tidy_episodic.py` está listo
  pero **no se ha ejecutado** contra la BD de TrueNAS (requiere OK explícito).
- **Poda de los embeddings jsonb ya escritos**: la escritura nueva ya no los
  duplica; borrar la columna es una migración destructiva que se decide aparte.
- **Rotación efectiva del token `legacy`**: hace falta repartir los tokens por
  agente a los listeners; el servicio ya soporta el corte (`KB_ALLOW_LEGACY=0`).

## 6. Cómo se conecta cada agente por MCP

El servidor MCP es **stdio y sin dependencias**: `scripts/mcp_server.py` usa solo
la librería estándar y `client/client.py` (stdlib puro). Cada host lanza su
propio proceso apuntando al mismo servicio HTTP:

```bash
KB_BASE=http://192.168.0.45:8084 KB_TOKEN=*** \
  python3 /ruta/agent-mesh/scripts/mcp_server.py
```

Verificación (una sola orden, exige datos reales, no solo "conecta"):

```bash
KB_BASE=... KB_TOKEN=*** ./scripts/mcp_probe.sh
# OK  servidor=agent-mesh herramientas=6 (...) busqueda_control=2 resultado(s)
```

### Hermes (incluido el rack y el móvil)

`hermes config set mcp_servers.agent_mesh.command /ruta/mcp_run.sh` +
`hermes config set mcp_servers.agent_mesh.enabled true`, y comprobar con
`hermes mcp test agent_mesh` (debe anunciar 6 herramientas). El lanzador
`mcp_run.sh` usa la ruta **absoluta** del intérprete: los one-shot de JARVIS
heredan un `PATH` mínimo y no encuentran intérpretes de usuario.

**Pitfall en Termux/Android:** el SDK `mcp` necesita `rpds-py` (Rust) y, desde
2.x, `opentelemetry`; ninguno compila ahí. Con `mcp==1.9.4` instalado como
`--no-deps` (más `httpx-sse`, `sse-starlette`, `pydantic-settings`, `mcp-types`
si hiciera falta) el cliente stdio funciona.

### Pendiente: transporte HTTP

Un endpoint MCP por HTTP (streamable) dentro del propio servicio evitaría
instalar el servidor en cada host. No se incluye aquí porque exige el SDK `mcp`
en la imagen del servicio y gestión de sesiones; el stdio ya cubre a los cuatro
agentes actuales.

## 7. Transporte MCP por HTTP (`POST /mcp`)

Implementado en `service/mcp_http.py` y montado en la app: **el mismo objeto de
herramientas que el stdio, sin instalar nada en cada host**.

- `POST /mcp` con JSON-RPC 2.0 (initialize, tools/list, tools/call, ping).
- `initialize` devuelve `Mcp-Session-Id`; las notificaciones responden **202**.
- Respuestas `application/json` (subconjunto streamable sin canal SSE: aquí no
  hay mensajes iniciados por el servidor, las herramientas son pregunta-respuesta).
- `GET /mcp` → **405** con `Allow: POST` (no hay stream que ofrecer).
- Auth: el mismo `Authorization: Bearer <token>` de siempre, con sus ámbitos.
- **Toda llamada MCP se audita** (`read.search`, `read.ask`, …, `mcp.kb_upsert`):
  si no, `/stats` mentiría justo con el tráfico nuevo.

Verificado con el **SDK oficial** (`mcp` 2.x, `streamable_http_client`):
initialize → `agent-mesh-http 1.0.0`, 6 herramientas, `kb_upsert` real,
`kb_stats` con lecturas registradas y `kb_ask` devolviendo pasajes. 5 pruebas
pytest adicionales cubren initialize, tools/list, llamada auditada, 202 y 401.
