"""agent-mesh — recuperación con citas (`POST /ask`).

Qué es y qué no es: NO llama a ningún modelo (la regla del homelab es que nada
sale a IA externa, y meter un LLM aquí dentro duplicaría la síntesis que ya
hace el agente que pregunta). Devuelve **pasajes con su `node_id`**, para que
la respuesta final del agente sea trazable: toda afirmación se puede señalar
sobre un nodo concreto del grafo.

Recuperación en tres vías y fusión por rangos recíprocos (RRF):
  - léxica   → FTS de PostgreSQL (`store.search`)
  - vectorial→ pgvector / coseno (`store.similar`)
  - grafo    → vecinos a 1 salto de los mejores resultados

RRF evita el clásico problema de mezclar puntuaciones incompatibles (ts_rank
no está en la misma escala que un coseno): solo importa la posición.
"""
from __future__ import annotations

import re

RRF_K = 60          # constante estándar de Reciprocal Rank Fusion
MAX_TEXT = 600      # recorte del pasaje devuelto


def _snippet(text: str, question: str, size: int = MAX_TEXT) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= size:
        return text
    words = [w for w in re.findall(r"[a-záéíóúüñ0-9]{4,}", (question or "").lower())]
    low = text.lower()
    pos = -1
    for w in words:
        pos = low.find(w)
        if pos >= 0:
            break
    if pos < 0:
        return text[:size] + "…"
    start = max(0, pos - size // 3)
    end = min(len(text), start + size)
    frag = text[start:end]
    return ("…" if start else "") + frag + ("…" if end < len(text) else "")


def ask(store, question: str, limit: int = 8, hops: int = 1,
        scopes: frozenset[str] | None = None) -> dict:
    """Devuelve pasajes citables ordenados por relevancia fusionada."""
    from policy import ALL_SCOPES, filter_nodes

    scopes = scopes or ALL_SCOPES
    question = (question or "").strip()
    if not question:
        raise ValueError("pregunta vacía")

    pool = max(limit * 2, 10)
    fts: list[dict] = []
    vec: list[dict] = []
    try:
        fts = store.search(question, pool, full=False)
    except Exception as e:
        print(f"[kb] ask: FTS falló ({e})")
    try:
        vec = store.similar(question, pool)
    except Exception as e:
        print(f"[kb] ask: vectorial falló ({e})")

    acc: dict[int, dict] = {}

    def add(node: dict, why: str, rank: int) -> None:
        nid = node.get("id")
        if nid is None:
            return
        item = acc.setdefault(nid, {
            "node_id": nid,
            "label": node.get("label"),
            "name": node.get("name"),
            "text": node.get("text") or "",
            "score": 0.0,
            "why": [],
            "source_kind": "direct",
        })
        item["score"] += 1.0 / (RRF_K + rank)
        if why not in item["why"]:
            item["why"].append(why)

    for i, n in enumerate(fts):
        add(n, "fts", i + 1)
    for i, n in enumerate(vec):
        add(n, "vector", i + 1)

    # tercera vía: el grafo. Los vecinos de los mejores resultados suelen ser
    # el contexto que la búsqueda textual no alcanza.
    seeds = sorted(acc.values(), key=lambda x: -x["score"])[:3]
    for seed in seeds:
        try:
            nb = store.neighbors(int(seed["node_id"]), hops, 10)
        except Exception:
            continue
        for i, n in enumerate(nb.get("nodes", []) if isinstance(nb, dict) else []):
            if n.get("id") == seed["node_id"]:
                continue
            add({"id": n.get("id"), "label": n.get("label"),
                 "name": n.get("name"), "text": n.get("text") or ""},
                "graph", 20 + i)
            acc[int(n["id"])]["source_kind"] = "neighbor"

    items = filter_nodes(list(acc.values()), scopes)
    items.sort(key=lambda x: -x["score"])
    passages = []
    for it in items[:limit]:
        passages.append({
            "node_id": it["node_id"],
            "label": it["label"],
            "name": it["name"],
            "score": round(it["score"], 5),
            "why": it["why"],
            "kind": it["source_kind"],
            "snippet": _snippet(it["text"], question),
        })

    return {
        "question": question,
        "passages": passages,
        "answer": None,
        "note": ("Recuperación con citas: la síntesis la hace el agente que "
                 "pregunta. Cita siempre `node_id` al responder."),
        "coverage": {
            "fts_hits": len(fts),
            "vector_hits": len(vec),
            "passages": len(passages),
        },
    }
