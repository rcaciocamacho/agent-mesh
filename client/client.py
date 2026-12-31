"""
agent-mesh client — acceso al knowledge graph compartido.

Stdlib puro (urllib) para que cualquier agente (Hermes local/rack, Mako,
JARVIS) lo use sin instalar dependencias. Apunta al servicio del rack.

Uso:
    from client import Client
    kb = Client("http://rack:8084", token="...")
    kb.upsert_node("Concepto", "data", text="...", properties={...})
    kb.upsert_edge("RELACIONADO_CON", s, t)
    kb.search("presencia jarvis")
    kb.graph(node_id)

Failover (F4 spec 02): base_url acepta UNA url o VARIAS separadas por coma
    kb = Client("http://192.168.0.45:8084,http://192.168.0.26:18085", token="...")
Cada petición prueba las bases EN ORDEN y conmuta a la siguiente solo ante
errores de CONEXIÓN (red caída, timeout, servidor apagado). Las respuestas
HTTP válidas (incluido 401/404/409) NO disparan failover: el servicio está
vivo, el error es de la petición. Si todas las bases fallan, se lanza el
error de la primera.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

class Client:
    def __init__(self, base_url: str | list[str], token: str = "",
                 timeout: float = 10.0):
        # acepta string con una URL, string con comas (varias), o lista
        if isinstance(base_url, str):
            bases = [b.strip() for b in base_url.split(",") if b.strip()]
        else:
            bases = list(base_url)
        if not bases:
            raise ValueError("base_url vacío")
        self.bases = [b.rstrip("/") for b in bases]
        self.token = token
        self.timeout = timeout

    # ── bajo nivel ─────────────────────────────────────────────────────────
    def _req(self, method: str, path: str, payload=None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        first_err: Exception | None = None
        for base in self.bases:
            url = f"{base}{path}"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode("utf-8") or "{}")
            except urllib.error.HTTPError as e:
                # respuesta HTTP válida (401/404/409/...): el servicio está
                # vivo → NO conmutar, devolver el error de esta base
                body = e.read().decode("utf-8", "ignore")
                raise RuntimeError(f"HTTP {e.code} en {method} {path}: {body}") from e
            except Exception as e:
                # error de conexión → intentar la siguiente base
                if first_err is None:
                    first_err = e
                continue
        # todas las bases fallaron por conexión
        raise RuntimeError(
            f"sin conexión a agent-mesh ({len(self.bases)} base(s)): {first_err}"
        ) from first_err

    # ── API pública ────────────────────────────────────────────────────────
    def health(self) -> dict:
        return self._req("GET", "/health")

    def schema(self) -> dict:
        return self._req("GET", "/schema")

    def upsert_node(self, label: str, name: str, text: str = "",
                    properties: dict | None = None,
                    ttl_seconds: int | None = None,
                    if_match: int | None = None) -> dict:
        """Crea/actualiza un nodo.

        ttl_seconds → nodo efímero (memoria episódica): caduca solo.
        if_match    → bloqueo optimista: 409 si la versión cambió.
        """
        import urllib.parse
        path = f"/n/{urllib.parse.quote(label)}/{urllib.parse.quote(name)}"
        body = {"label": label, "name": name, "text": text,
                "properties": properties or {}}
        if ttl_seconds:
            body["ttl_seconds"] = int(ttl_seconds)
        if if_match is not None:
            body["if_match"] = int(if_match)
        return self._req("PUT", path, body)

    def delete_node(self, label: str, name: str) -> dict:
        import urllib.parse
        path = f"/n/{urllib.parse.quote(label)}/{urllib.parse.quote(name)}"
        return self._req("DELETE", path)

    def upsert_edge(self, etype: str, source: int, target: int,
                    properties: dict | None = None) -> dict:
        import urllib.parse
        return self._req("PUT", f"/e/{urllib.parse.quote(etype)}", {
            "type": etype, "source": source, "target": target,
            "properties": properties or {}})

    def search(self, q: str, limit: int = 10, full: bool = False) -> list[dict]:
        """full=True devuelve el `text` completo; por defecto llega un extracto.

        El servicio devuelve un ts_headline (~320 car.) salvo full=1. Los usos
        que necesitan el cuerpo entero (cuerpos de mensajes, matching por
        palabras) tienen que pedirlo explícitamente.
        """
        import urllib.parse
        extra = "&full=1" if full else ""
        resp = self._req("GET", f"/search?q={urllib.parse.quote(q)}&limit={limit}{extra}")
        return resp.get("results", [])

    def similar(self, text: str, limit: int = 10) -> list[dict]:
        resp = self._req("POST", f"/similar?limit={limit}", {"text": text})
        return resp.get("results", [])

    def graph(self, node_id: int, hops: int = 1) -> dict:
        return self._req("POST", f"/graph?node={node_id}&hops={hops}")

    # ── recuperación y observabilidad ──────────────────────────────────────
    def ask(self, question: str, limit: int = 8, hops: int = 1) -> dict:
        """Pasajes citables para una pregunta (sin LLM; la síntesis es tuya).

        Devuelve {"passages": [{"node_id", "label", "name", "score", "why",
        "snippet"}]}: cita el `node_id` al responder.
        """
        return self._req("POST", f"/ask?limit={limit}&hops={hops}",
                         {"question": question})

    def stats(self, days: int = 7) -> dict:
        """¿Se usa la KB? Lecturas, escrituras, atribución y latencias."""
        return self._req("GET", f"/stats?days={days}")

    def history(self, label: str, name: str, limit: int = 20) -> list[dict]:
        """Versiones anteriores de un nodo (qué sabíamos antes)."""
        import urllib.parse
        path = (f"/history/{urllib.parse.quote(label)}/"
                f"{urllib.parse.quote(name)}?limit={limit}")
        return self._req("GET", path).get("versions", [])

    def list_nodes(self, label: str | None = None, prefix: str | None = None,
                   limit: int = 100, offset: int = 0) -> list[dict]:
        """Listado paginado (mantenimiento, auditoría de contenido)."""
        import urllib.parse
        qs = [f"limit={limit}", f"offset={offset}"]
        if label:
            qs.append("label=" + urllib.parse.quote(label))
        if prefix:
            qs.append("prefix=" + urllib.parse.quote(prefix))
        return self._req("GET", "/nodes?" + "&".join(qs)).get("results", [])

    # ── documentos (migración 008) ─────────────────────────────────────────
    def doc_upsert(self, doc: dict, chunks: list[dict],
                   timeout: float | None = None) -> dict:
        """Alta/reingesta de un documento con sus fragmentos ya embebidos (768).

        El payload pesa (vectores); se usa un timeout propio más largo.
        """
        payload = dict(doc)
        payload["chunks"] = chunks
        old = self.timeout
        if timeout is not None:
            self.timeout = timeout
        try:
            return self._req("POST", "/documents", payload)
        finally:
            self.timeout = old

    def doc_search(self, q: str, limit: int = 8, doc: str | None = None,
                   tags: list[str] | None = None) -> dict:
        body: dict = {"q": q}
        if doc:
            body["doc"] = doc
        if tags:
            body["tags"] = list(tags)
        return self._req("POST", f"/doc/search?limit={limit}", body)

    def doc_ask(self, question: str, limit: int = 8, doc: str | None = None,
                tags: list[str] | None = None) -> dict:
        body: dict = {"question": question}
        if doc:
            body["doc"] = doc
        if tags:
            body["tags"] = list(tags)
        return self._req("POST", f"/doc/ask?limit={limit}", body)

    def doc_list(self, tag: str | None = None, q: str | None = None,
                 limit: int = 50, offset: int = 0) -> list[dict]:
        import urllib.parse
        qs = [f"limit={limit}", f"offset={offset}"]
        if tag:
            qs.append("tag=" + urllib.parse.quote(tag))
        if q:
            qs.append("q=" + urllib.parse.quote(q))
        return self._req("GET", "/documents?" + "&".join(qs)).get("results", [])

    def doc_get(self, slug: str) -> dict | None:
        """Metadatos + secciones de un documento; None si no existe."""
        import urllib.parse
        try:
            return self._req("GET", "/documents/" + urllib.parse.quote(slug))
        except RuntimeError as e:
            if "HTTP 404" in str(e):
                return None
            raise

    def doc_lookup(self, sha: str | None = None,
                   content_sha: str | None = None) -> dict:
        """¿Ya está ingerido este fichero (sha256) o este texto (content_sha)?"""
        import urllib.parse
        qs = []
        if sha:
            qs.append("sha=" + urllib.parse.quote(sha))
        if content_sha:
            qs.append("content_sha=" + urllib.parse.quote(content_sha))
        return self._req("GET", "/documents/lookup?" + "&".join(qs))

    def doc_read(self, slug: str, chunk: int | None = None, offset: int = 0,
                 limit: int = 20) -> dict:
        import urllib.parse
        qs = [f"offset={offset}", f"limit={limit}"]
        if chunk is not None:
            qs.append(f"chunk={int(chunk)}")
        path = f"/documents/{urllib.parse.quote(slug)}/read?" + "&".join(qs)
        return self._req("GET", path)

    def doc_delete(self, slug: str) -> dict:
        import urllib.parse
        return self._req("DELETE", "/documents/" + urllib.parse.quote(slug))
