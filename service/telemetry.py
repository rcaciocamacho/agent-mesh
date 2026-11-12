"""agent-mesh — telemetría de lecturas y métricas de uso.

Hasta ahora `audit_log` solo registraba escrituras: no había forma de saber si
los agentes usaban de verdad la KB. Este módulo centraliza el registro de
lecturas (`read.*`) y el agregado que responde a la pregunta del millón:
«¿esto le sirve a alguien?».

Regla de diseño: la telemetría **nunca** puede tumbar una lectura. Todo va en
try/except y, si el audit falla, se escribe una línea en stdout y se sigue.
"""
from __future__ import annotations

import time
from contextlib import contextmanager

READ_ACTIONS = ("read.search", "read.similar", "read.graph", "read.ask",
                "read.schema", "read.stats", "read.history")


@contextmanager
def timer():
    """Cronómetro en ms para envolver una lectura.

    Uso:
        with timer() as t:
            results = store().search(...)
        audit_read(agent, "read.search", {"q": q, "n": len(results)}, t["ms"])
    """
    box = {"ms": 0}
    start = time.perf_counter()
    try:
        yield box
    finally:
        box["ms"] = int((time.perf_counter() - start) * 1000)


def audit_read(store_factory, agent: str | None, action: str, detail: dict,
               ms: int) -> None:
    """Registra una lectura. Best-effort absoluto: jamás propaga error."""
    if action not in READ_ACTIONS:
        action = "read.other"
    payload = dict(detail or {})
    payload["ms"] = int(ms)
    # recorta lo que no aporta y podría crecer sin control
    if "q" in payload and isinstance(payload["q"], str):
        payload["q"] = payload["q"][:200]
    try:
        store_factory().audit(agent or "anonymous", action, payload)
    except Exception as e:  # telemetría best-effort
        print(f"[kb] aviso telemetría {action} falló: {e}")


def summarize(rows: list[dict], days: int = 7) -> dict:
    """Agrega filas de audit_log (action, agent, created_at, detail, ms)."""
    from collections import Counter, defaultdict

    reads = [r for r in rows if str(r.get("action", "")).startswith("read.")]
    writes = [r for r in rows if not str(r.get("action", "")).startswith("read.")]
    by_action = Counter(r["action"] for r in reads)
    by_agent_read = Counter(r.get("agent") or "anonymous" for r in reads)
    by_agent_write = Counter(r.get("agent") or "anonymous" for r in writes)
    queries = Counter()
    lat = []
    for r in reads:
        d = r.get("detail") or {}
        if isinstance(d, str):
            import json
            try:
                d = json.loads(d)
            except Exception:
                d = {}
        q = d.get("q")
        if q:
            queries[str(q)] += 1
        ms = d.get("ms")
        if isinstance(ms, int):
            lat.append(ms)

    lat.sort()

    def pct(p: float) -> int | None:
        if not lat:
            return None
        idx = min(len(lat) - 1, int(round((len(lat) - 1) * p)))
        return lat[idx]

    total_w = len(writes) or 1
    legacy = by_agent_write.get("legacy", 0)
    return {
        "days": days,
        "reads": len(reads),
        "writes": len(writes),
        "reads_by_action": dict(by_action.most_common()),
        "reads_by_agent": dict(by_agent_read.most_common(10)),
        "writes_by_agent": dict(by_agent_write.most_common(10)),
        "legacy_share": round(legacy / total_w, 3),
        "top_queries": [{"q": q, "n": n} for q, n in queries.most_common(10)],
        "latency_ms": {"p50": pct(0.50), "p95": pct(0.95),
                       "max": lat[-1] if lat else None},
        "veredicto": _veredicto(len(reads), len(writes)),
    }


def _veredicto(reads: int, writes: int) -> str:
    """Lectura en una línea, para que nadie tenga que interpretar la tabla."""
    if reads == 0 and writes > 0:
        return "nadie lee: se escribe conocimiento que no se consume"
    if reads == 0 and writes == 0:
        return "sin actividad en la ventana"
    ratio = reads / max(writes, 1)
    if ratio < 0.1:
        return "uso marginal: menos de 1 lectura por cada 10 escrituras"
    if ratio < 0.5:
        return "uso moderado: la KB se consulta menos de lo que se escribe"
    return "uso sano: se lee tanto o más de lo que se escribe"
