#!/usr/bin/env python3
"""agent-mesh — recalcula los embeddings con el proveedor configurado.

Cambiar de hashing de n-gramas a un modelo real (bge-m3 vía Ollama en la LAN)
no toca a los clientes: mismos endpoints, misma columna. Lo único que hay que
hacer es volver a embeber el corpus, y eso es este script.

    KB_EMBEDDER=ollama KB_EMBED_URL=http://192.168.0.46:11434 \\
        python scripts/reembed.py --base ... --token ... [--apply]

Sin `--apply` mide y no escribe: compara la similitud de 3 consultas de control
antes y después, para decidir con datos si el cambio de modelo mejora.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
from client import Client  # noqa: E402

CONTROL = [
    "conciliacion de festivos trabajados",
    "despliegue de uniwebadmin en produccion",
    "jarvis wake word microfono",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--limit", type=int, default=5000)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    kb = Client(a.base, token=a.token, timeout=60)
    cols = ["id", "label", "name", "text", "properties"]
    nodes, offset = [], 0
    while True:
        lote = kb.list_nodes(limit=500, offset=offset)
        if not lote:
            break
        nodes.extend(lote)
        offset += 500
        if offset >= a.limit:
            break
    print(f"nodos a re-embear: {len(nodes)}")

    print("\nantes (top-3 por consulta de control):")
    for q in CONTROL:
        top = kb.similar(q, 3)
        print(f"  {q[:38]:<40} -> " + " | ".join(x["name"][:26] for x in top))

    if not a.apply:
        print("\nDRY-RUN: nada escrito. Repite con --apply para recalcular.")
        return 0

    ok = 0
    for i, n in enumerate(nodes, 1):
        try:
            kb.upsert_node(n["label"], n["name"], n.get("text") or "",
                           properties=n.get("properties") or {})
            ok += 1
        except Exception as e:
            print(f"  fallo {n['name'][:40]}: {e}")
        if i % 200 == 0:
            print(f"  {i}/{len(nodes)}")
    print(f"\nre-embebidos: {ok}/{len(nodes)}")
    print("\ndespues:")
    for q in CONTROL:
        top = kb.similar(q, 3)
        print(f"  {q[:38]:<40} -> " + " | ".join(x["name"][:26] for x in top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
