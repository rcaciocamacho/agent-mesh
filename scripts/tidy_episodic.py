#!/usr/bin/env python3
"""agent-mesh — consolida memoria episódica duplicada y le pone caducidad.

Problema que resuelve: el grafo tenía 836 nodos `Memoria`, con hasta 15 copias
del mismo hilo (`Conv-AAAA-MM-DD-…`, `foro:msg:…`) y 0 nodos con TTL. Es decir:
memoria episódica guardada como conocimiento eterno.

Qué hace:
  1. lista los nodos del label indicado (por defecto `Memoria`);
  2. agrupa por prefijo normalizado (sin fecha, sin sufijos -2/_v2);
  3. propone un canónico por grupo (el más reciente; texto más largo si empatan);
  4. **--apply**: escribe en el canónico `properties.fuentes` con los nombres
     absorbidos y pone `ttl_seconds` al resto para que caduque solo.

Seguro por defecto: sin `--apply` solo imprime el plan. Nunca borra nodos.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
from client import Client  # noqa: E402

FECHA = re.compile(r"\d{4}[-_]?\d{2}[-_]?\d{2}")
SUFIJO = re.compile(r"[-_ ]?(v|version)?\d{1,3}$", re.I)


def prefijo(nombre: str) -> str:
    n = FECHA.sub("", nombre.lower())
    n = SUFIJO.sub("", n)
    n = re.sub(r"[-_\s]+", "-", n).strip("-")
    return n[:60] or nombre.lower()


def plan(nodes: list[dict], min_dups: int) -> list[dict]:
    grupos: dict[str, list[dict]] = defaultdict(list)
    for n in nodes:
        grupos[prefijo(n["name"])].append(n)
    out = []
    for p, g in grupos.items():
        if len(g) < min_dups:
            continue
        g = sorted(g, key=lambda x: (str(x.get("updated_at") or ""),
                                     len(x.get("text") or "")), reverse=True)
        out.append({"prefijo": p, "n": len(g), "canonico": g[0], "absorbe": g[1:]})
    out.sort(key=lambda x: -x["n"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--label", default="Memoria")
    ap.add_argument("--min-dups", type=int, default=2)
    ap.add_argument("--ttl-days", type=int, default=90,
                    help="caducidad que se pone a los duplicados absorbidos")
    ap.add_argument("--limit", type=int, default=2000)
    ap.add_argument("--apply", action="store_true", help="escribe cambios (por defecto: plan)")
    a = ap.parse_args()

    kb = Client(a.base, token=a.token, timeout=30)
    nodes = kb.list_nodes(label=a.label, limit=a.limit)
    grupos = plan(nodes, a.min_dups)

    print(f"label={a.label} nodos={len(nodes)} grupos_duplicados={len(grupos)} "
          f"absorberian={sum(g['n'] - 1 for g in grupos)}")
    for g in grupos[:15]:
        print(f"  x{g['n']:<3} {g['prefijo'][:52]:<54} canonico={g['canonico']['name'][:56]}")

    if not a.apply:
        print("\nDRY-RUN: nada escrito. Repite con --apply para consolidar.")
        return 0

    ttl = a.ttl_days * 86400
    hechos = 0
    for g in grupos:
        canon = g["canonico"]
        props = dict(canon.get("properties") or {})
        fuentes = list(props.get("fuentes") or [])
        fuentes += [x["name"] for x in g["absorbe"] if x["name"] not in fuentes]
        props["fuentes"] = fuentes[:50]
        props.setdefault("consolidado_por", "tidy_episodic")
        kb.upsert_node(canon["label"], canon["name"], canon.get("text") or "",
                       properties=props)
        for old in g["absorbe"]:
            kb.upsert_node(old["label"], old["name"], old.get("text") or "",
                           properties=dict(old.get("properties") or {}),
                           ttl_seconds=ttl)
        hechos += 1
    print(f"APLICADO: {hechos} grupo(s) consolidados; "
          f"{sum(g['n'] - 1 for g in grupos)} nodo(s) con caducidad de {a.ttl_days} dias")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
