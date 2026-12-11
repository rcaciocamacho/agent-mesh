#!/usr/bin/env python3
"""devkit — lo que se hace todos los días, en un comando.

Subcomandos:

  estado  <proyecto>          dónde está el repo de verdad: rama, atraso, sucio, últimos gates
  gates   <proyecto>          ejecuta los gates y deja el resultado apuntado
  revisar <proyecto> <rango>  dossier del diff para revisar (migraciones, i18n, pruebas, áreas)
  e2e     <proyecto>          contenedores efímeros + Playwright, con limpieza al salir
  hook    <proyecto>          instala un pre-push que ejecuta los gates y no deja subir en rojo

Configuración: los proyectos de fábrica están abajo. Para cambiar rutas o añadir uno:
  ~/.config/devkit.json   {"proyectos": {"mi_api": {"dir": "~/repos/miapi", "gates": "make check"}}}

Estado guardado (última ejecución de gates, último despliegue):
  ~/.local/state/devkit/<proyecto>.json
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

CONFIG = Path(os.path.expanduser("~/.config/devkit.json"))
ESTADO = Path(os.path.expanduser("~/.local/state/devkit"))

POR_DEFECTO = {
    "ssx": {
        "dir": "~/Desarrollo/Repositorios/SafeShareX",
        "gates": "npm run gates",
        "rama": "main",
        "e2e": "ssx",
    },
    "uwa": {
        "dir": "~/UniWebAdmin",
        "gates": None,
        "rama": "main",
    },
}


def proyectos() -> dict:
    base = dict(POR_DEFECTO)
    if CONFIG.exists():
        try:
            extra = json.loads(CONFIG.read_text(encoding="utf-8")).get("proyectos", {})
            for nombre, cfg in extra.items():
                base[nombre] = {**base.get(nombre, {}), **cfg}
        except Exception as error:  # configuración rota: se avisa y se sigue con los de fábrica
            print("aviso: ~/.config/devkit.json no se pudo leer:", error)
    return base


def proyecto(nombre: str) -> dict:
    todos = proyectos()
    if nombre not in todos:
        print("proyecto desconocido:", nombre)
        print("conocidos:", ", ".join(sorted(todos)))
        sys.exit(2)
    cfg = dict(todos[nombre])
    cfg["dir"] = os.path.expanduser(cfg["dir"])
    cfg["nombre"] = nombre
    return cfg


def correr(cmd: str, cwd: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, check=check)


def git(cfg: dict, *args: str) -> str:
    """Sin shell: un argumento con espacios (el formato de log) tiene que llegar entero."""
    proc = subprocess.run(["git", *args], cwd=cfg["dir"], capture_output=True, text=True)
    return proc.stdout.strip()


def leer_estado(nombre: str) -> dict:
    fichero = ESTADO / f"{nombre}.json"
    try:
        return json.loads(fichero.read_text(encoding="utf-8"))
    except Exception:
        return {}


def guardar_estado(nombre: str, datos: dict) -> None:
    ESTADO.mkdir(parents=True, exist_ok=True)
    fichero = ESTADO / f"{nombre}.json"
    previo = leer_estado(nombre)
    previo.update(datos)
    fichero.write_text(json.dumps(previo, ensure_ascii=False, indent=2), encoding="utf-8")


def hace(segundos: float) -> str:
    if segundos < 90:
        return "hace %d s" % segundos
    if segundos < 5400:
        return "hace %d min" % (segundos / 60)
    if segundos < 172800:
        return "hace %d h" % (segundos / 3600)
    return "hace %d días" % (segundos / 86400)


# ── estado ──────────────────────────────────────────────────────────────────
def cmd_estado(cfg: dict) -> int:
    d = cfg["dir"]
    if not os.path.isdir(d):
        print(f"{cfg['nombre']}: no existe {d}")
        return 2
    rama = cfg.get("rama", "main")
    correr(f"git fetch -q origin 2>/dev/null", d)
    head = git(cfg, "rev-parse", "--short", "HEAD")
    remoto = git(cfg, "rev-parse", "--short", f"origin/{rama}")
    detras = git(cfg, "rev-list", "--count", f"HEAD..origin/{rama}") or "?"
    delante = git(cfg, "rev-list", "--count", f"origin/{rama}..HEAD") or "?"
    sucios = [l for l in git(cfg, "status", "--porcelain").splitlines() if l.strip()]
    ultimo = git(cfg, "log", "-1", "--pretty=%ad · %s", "--date=format:%d/%m %H:%M")
    estado = leer_estado(cfg["nombre"])

    print(f"{cfg['nombre']} · {d}")
    print(f"  rama    {rama} · HEAD {head} · origin {remoto} · {detras} detrás / {delante} delante")
    print(f"  árbol   {len(sucios)} ficheros sin commitear" + ("" if not sucios else " → " + ", ".join(s.split()[-1] for s in sucios[:3])))
    print(f"  último  {ultimo[:110]}")
    gates = estado.get("gates")
    if gates:
        edad = hace(time.time() - gates["cuando"])
        print(f"  gates   {'verde' if gates['ok'] else 'ROJO'} · {edad} · {gates.get('resumen', '')}")
    else:
        print("  gates   sin ejecutar en esta máquina")
    despliegue = estado.get("despliegue")
    if despliegue:
        print(f"  deploy  {despliegue['sha']} · {hace(time.time() - despliegue['cuando'])} · {despliegue.get('nota', '')}")
    return 0


# ── gates ───────────────────────────────────────────────────────────────────
def cmd_gates(cfg: dict) -> int:
    orden = cfg.get("gates")
    if not orden:
        print(f"{cfg['nombre']}: no tiene gates configurados")
        return 2
    print(f"gates de {cfg['nombre']}: {orden}")
    inicio = time.time()
    proc = correr(orden, cfg["dir"])
    salida = (proc.stdout or "") + (proc.stderr or "")
    ok = proc.returncode == 0
    lineas = [l for l in salida.splitlines() if l.strip()]
    resumen = next((l for l in reversed(lineas) if any(k in l for k in ("DOCS OK", "ARQUITECTURA OK", "built in", "pass", "fail"))), "")
    guardar_estado(cfg["nombre"], {
        "gates": {
            "ok": ok,
            "cuando": time.time(),
            "segundos": round(time.time() - inicio, 1),
            "resumen": resumen.strip()[:120],
        }
    })
    if not ok:
        print("\n".join(lineas[-25:]))
        print(f"GATES ROJO en {round(time.time() - inicio)} s")
        return 1
    print(f"GATES VERDE en {round(time.time() - inicio)} s · {resumen.strip()[:100]}")
    return 0


# ── revisar ─────────────────────────────────────────────────────────────────
def cmd_revisar(cfg: dict, rango: str) -> int:
    d = cfg["dir"]
    commits = git(cfg, "rev-list", "--count", rango)
    if not commits.isdigit() or commits == "0":
        print("rango sin commits:", rango)
        return 2
    ficheros = [f for f in git(cfg, "diff", "--name-only", rango).splitlines() if f]
    stat = git(cfg, "diff", "--stat", rango).splitlines()[-1:]
    print(f"{cfg['nombre']} · {rango} · {commits} commits · {len(ficheros)} ficheros")
    print("  " + (stat[0].strip() if stat else ""))
    print("\ncommits:")
    for linea in git(cfg, "log", "--reverse", "--pretty=  %h %s", rango).splitlines():
        print(linea[:130])
    migraciones = [f for f in ficheros if "/migrations/" in f]
    i18n = [f for f in ficheros if f.endswith(".po")]
    pruebas = [f for f in ficheros if "/test" in f or f.endswith("_test.py") or ".test." in f]
    areas = {}
    for f in ficheros:
        clave = "/".join(f.split("/")[:2]) if "/" in f else f
        areas[clave] = areas.get(clave, 0) + 1
    print("\nlo que pide el rango:")
    print("  migraciones:", ", ".join(m.split("/")[-1] for m in migraciones) or "ninguna")
    print("  traducciones:", len(i18n), "| pruebas:", len(pruebas))
    print("  por área:", ", ".join(f"{k} ({v})" for k, v in sorted(areas.items(), key=lambda x: -x[1])[:8]))
    print("\nchecklist (la que aplico al revisar):")
    for punto in (
        "correctitud y casos límite",
        "arquitectura: vistas finas, lógica en services/selectors, tipos",
        "i18n: todo lo visible con gettext/{% trans %}",
        "seguridad: permisos can_<level>, sin SQL crudo, sin secretos",
        "rendimiento: N+1, índices, consultas en bucles",
        "migraciones reversibles y seguras",
        "pruebas que cubren el cambio",
        "UI: convenciones de la casa",
    ):
        print("  [ ]", punto)
    return 0


# ── e2e ─────────────────────────────────────────────────────────────────────
def cmd_e2e(cfg: dict) -> int:
    if cfg.get("e2e") != "ssx":
        print(f"{cfg['nombre']}: sin receta de E2E")
        return 2
    if shutil.which("docker") is None:
        print("falta docker: sin contenedores no hay E2E (saltarse no es aprobar)")
        return 3
    d = cfg["dir"]
    pg, rd = "ssx-e2e-pg", "ssx-e2e-redis"
    base = "postgres://e2e:e2e@127.0.0.1:55432/safesharex_e2e"
    try:
        correr(f"docker rm -f {pg} {rd} 2>/dev/null", d)
        print("levantando Postgres y Redis…")
        correr(f"docker run -d --name {pg} -e POSTGRES_USER=e2e -e POSTGRES_PASSWORD=e2e "
               f"-e POSTGRES_DB=safesharex_e2e -p 127.0.0.1:55432:5432 postgres:16-alpine", d, check=True)
        correr(f"docker run -d --name {rd} -p 127.0.0.1:56379:6379 redis:7-alpine "
               f'redis-server --save "" --appendonly no', d, check=True)
        for _ in range(40):
            if correr(f"docker exec {pg} pg_isready -U e2e -d safesharex_e2e", d).returncode == 0:
                break
            time.sleep(1)
        else:
            print("Postgres no arrancó a tiempo")
            return 4
        print("migrando la base de pruebas…")
        mig = correr(f"DATABASE_URL={base} npm run migrar -w @safesharex/server", d)
        if mig.returncode != 0:
            print(mig.stdout[-800:], mig.stderr[-800:])
            return 5
        print("Playwright…\n")
        env = dict(os.environ, E2E_DATABASE_URL=base, E2E_REDIS_URL="redis://127.0.0.1:56379/0")
        proc = subprocess.run("npx playwright test", shell=True, cwd=d, env=env)
        return proc.returncode
    finally:
        correr(f"docker rm -f {pg} {rd} 2>/dev/null", d)
        print("\ncontenedores de pruebas retirados")


# ── hook ────────────────────────────────────────────────────────────────────
def cmd_hook(cfg: dict) -> int:
    d = cfg["dir"]
    if not os.path.isdir(os.path.join(d, ".git")):
        print("no es un repo git con worktree:", d)
        return 2
    ruta = os.path.join(d, ".git", "hooks", "pre-push")
    contenido = f"""#!/bin/sh
# Instalado por devkit: no se sube nada con los gates en rojo.
# Para saltarlo de verdad (y dejarlo escrito): DEVKIT=skip git push
[ "$DEVKIT" = "skip" ] && echo "gates saltados a propósito" && exit 0
exec devkit gates {cfg['nombre']}
"""
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(contenido)
    os.chmod(ruta, 0o755)
    print("pre-push instalado en", ruta)
    return 0


def main(argv: list) -> int:
    if len(argv) < 3 or argv[1] in ("-h", "--help", "ayuda"):
        print(__doc__)
        return 0 if len(argv) > 1 else 2
    orden, nombre = argv[1], argv[2]
    cfg = proyecto(nombre)
    if orden == "estado":
        return cmd_estado(cfg)
    if orden == "gates":
        return cmd_gates(cfg)
    if orden == "revisar":
        if len(argv) < 4:
            print("falta el rango: devkit revisar ssx origin/main..HEAD")
            return 2
        return cmd_revisar(cfg, argv[3])
    if orden == "e2e":
        return cmd_e2e(cfg)
    if orden == "hook":
        return cmd_hook(cfg)
    print("orden desconocida:", orden)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
