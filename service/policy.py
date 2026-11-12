"""agent-mesh — política de datos: tipos de arista y ámbitos de sensibilidad.

Dos problemas reales que resuelve este módulo:

1. `RELACIONADO_CON` era el 63% de las aristas y cualquier tipo nuevo entraba
   sin discusión. Aquí se declara el catálogo y, si se activa el modo estricto,
   se rechaza lo que no esté en él (un tipo con errata es una arista perdida).

2. El grafo es el mapa de la red (servicios, IPs, topología). Un token
   comprometido entregaba el homelab entero. Ahora cada nodo puede declarar
   `properties.sensitivity` y cada token puede llevar ámbitos: una lectura sin
   ámbito suficiente no ve el nodo.
"""
from __future__ import annotations

import json
import os

# ── tipos de arista ────────────────────────────────────────────────────────
EDGE_TYPES = {
    "RELACIONADO_CON",   # genérica: se mantiene por compatibilidad, no abusar
    "DEPENDE_DE",
    "IMPLEMENTA",
    "CONTRADICE",
    "SUSTITUYE",
    "USADO_POR",
    "GESTIONA",
    "ACTUALIZA",
    "BASADO_EN",
    "CONTINUACION_DE",
}
STRICT_EDGES = os.environ.get("KB_STRICT_EDGES", "0") == "1"


def edge_type_ok(etype: str) -> tuple[bool, str | None]:
    """(válido, motivo). En modo no estricto un tipo desconocido se acepta
    pero se avisa por stdout: así no se rompe a ningún cliente existente."""
    etype = (etype or "").strip().upper()
    if etype in EDGE_TYPES:
        return True, None
    if STRICT_EDGES:
        return False, (f"tipo de arista '{etype}' no permitido; "
                       f"usa uno de: {', '.join(sorted(EDGE_TYPES))}")
    print(f"[kb] aviso: tipo de arista no catalogado '{etype}'")
    return True, None


# ── sensibilidad ───────────────────────────────────────────────────────────
LEVELS = ("public", "interno", "secreto")
DEFAULT_LEVEL = "interno"
ALL_SCOPES = frozenset(LEVELS)


def node_level(node: dict) -> str:
    props = node.get("properties") or {}
    if isinstance(props, str):
        try:
            props = json.loads(props)
        except Exception:
            props = {}
    lvl = str(props.get("sensitivity", DEFAULT_LEVEL)).lower()
    return lvl if lvl in LEVELS else DEFAULT_LEVEL


def visible(node: dict, scopes: frozenset[str]) -> bool:
    """Un nodo se ve si el ámbito del token cubre su nivel."""
    if ALL_SCOPES <= scopes:
        return True
    return node_level(node) in scopes


def filter_nodes(rows: list[dict], scopes: frozenset[str]) -> list[dict]:
    if ALL_SCOPES <= scopes:
        return rows
    return [r for r in rows if visible(r, scopes)]


def parse_tokens(raw: str, legacy: str = "") -> dict[str, tuple[str, frozenset[str]]]:
    """Parsea KB_TOKENS a {token: (agente, scopes)}.

    Formatos aceptados (retrocompatibles):
      {"mako": "tok"}                                  → scopes = todos
      {"mako": {"token": "tok", "scopes": ["interno"]}} → scopes limitados
    El token legacy (KB_TOKEN) siempre tiene todos los ámbitos.
    """
    out: dict[str, tuple[str, frozenset[str]]] = {}
    if raw:
        try:
            data = json.loads(raw)
        except Exception as e:
            print(f"[kb] KB_TOKENS inválido ({e})")
            data = {}
        for agent, val in (data or {}).items():
            if isinstance(val, dict):
                tok = str(val.get("token", ""))
                sc = val.get("scopes") or list(LEVELS)
                scopes = frozenset(s for s in (str(x).lower() for x in sc) if s in LEVELS)
            else:
                tok, scopes = str(val), ALL_SCOPES
            if tok:
                out[tok] = (str(agent), scopes or ALL_SCOPES)
    if legacy:
        out.setdefault(legacy, ("legacy", ALL_SCOPES))
    return out
