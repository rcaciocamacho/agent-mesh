#!/usr/bin/env bash
# Backup de la KB de agent-mesh (F6 del spec 02).
# pg_dump del Postgres de TrueNAS → fichero con rotación. NO borra nada en origen.
#
# Uso:  bash scripts/backup_kb.sh [/ruta/al/.env]
#   - Lee KB_DSN del .env del repo (o de $KB_DSN si está exportado).
#   - Backup a: $KB_BACKUP_DIR (por defecto ./backups/)
#   - Retención: $KB_BACKUP_KEEP (por defecto 7 backups; 0 = infinito)
#   - Sube los dumps al bucket S3 (RustFS) si KB_RUSTFS_ENDPOINT/BUCKET están definidos.
#   - Log de errores de la subida: $KB_BACKUP_LOG (por defecto ~/.hermes/logs/kb_backup.log)
#
# Para programarlo (ej. diario a las 4:00) — log FUERA de /tmp (es tmpfs y se vacía al reiniciar):
#   0 4 * * * cd ~/Desarrollo/Repositorios/agent-mesh && bash scripts/backup_kb.sh >> ~/.hermes/logs/kb_backup.log 2>&1
set -euo pipefail

ts() { date -u +%FT%TZ; }

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${1:-$REPO_DIR/.env}"
BACKUP_DIR="${KB_BACKUP_DIR:-$REPO_DIR/backups}"
KEEP="${KB_BACKUP_KEEP:-7}"
LOG_FILE="${KB_BACKUP_LOG:-$HOME/.hermes/logs/kb_backup.log}"
# pg_dump puede no estar en el host (p.ej. MateBook sin clientes postgres).
# Permitir override, p.ej.: KB_PG_DUMP="docker exec agent-mesh-pg pg_dump"
#   o KB_PG_DUMP="docker exec <contenedor> pg_dump"
PG_DUMP_CMD="${KB_PG_DUMP:-pg_dump}"

# resolver KB_DSN y credenciales RustFS: variable de entorno > .env
if [[ -f "$ENV_FILE" ]]; then
  for VAR in KB_DSN KB_RUSTFS_ENDPOINT KB_RUSTFS_KEY KB_RUSTFS_SECRET \
             KB_RUSTFS_BUCKET KB_RUSTFS_KEEP_DAYS; do
    if [[ -z "${!VAR:-}" ]]; then
      # sin "|| true", con set -euo pipefail una variable ausente (p.ej.
      # KB_RUSTFS_*) aborta el script y el backup no se hace... en silencio.
      VAL="$(grep -E "^$VAR=" "$ENV_FILE" | head -1 | cut -d= -f2- || true)"
      [[ -n "$VAL" ]] && export "$VAR=$VAL"
    fi
  done
fi
if [[ -z "${KB_DSN:-}" ]]; then
  echo "[$(ts)] ERROR: KB_DSN no definido (ni en entorno ni en $ENV_FILE)" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR" "$(dirname "$LOG_FILE")"
TS="$(date +%Y%m%d-%H%M%S)"
OUT="$BACKUP_DIR/agentmesh-$TS.sql.gz"

echo "[$(ts)] == backup $TS =="
$PG_DUMP_CMD --no-owner --no-privileges "$KB_DSN" | gzip > "$OUT"
SIZE="$(du -h "$OUT" | cut -f1)"
echo "[$(ts)]    ✓ $OUT ($SIZE)"

# rotación
if [[ "$KEEP" -gt 0 ]]; then
  COUNT="$(ls -1 "$BACKUP_DIR"/agentmesh-*.sql.gz 2>/dev/null | wc -l)"
  while [[ "$COUNT" -gt "$KEEP" ]]; do
    OLD="$(ls -1t "$BACKUP_DIR"/agentmesh-*.sql.gz | tail -1)"
    echo "[$(ts)]    🧹 rotación: eliminando $OLD"
    rm -f "$OLD"
    COUNT=$((COUNT-1))
  done
fi

# ── sync a RustFS (S3 en TrueNAS) ───────────────────────────────────────────
# Si KB_RUSTFS_ENDPOINT/BUCKET están definidos, sube los backups del directorio
# al bucket (sólo los que falten o cambien de tamaño) y limpia los antiguos
# (mismo patrón que neurovegatea-sync). Credenciales desde .env; nunca hardcodeadas.
sync_rustfs() {
  local PY_BIN="${KB_RUSTFS_PY:-python3}"
  local KEEP_DAYS="${KB_RUSTFS_KEEP_DAYS:-90}"
  if [[ -z "${KB_RUSTFS_ENDPOINT:-}" || -z "${KB_RUSTFS_BUCKET:-}" ]]; then
    echo "[$(ts)]    (RustFS no configurado — salto)"
    return 0
  fi
  if ! "$PY_BIN" -c "import boto3" 2>/dev/null; then
    echo "[$(ts)]    ⚠️ boto3 no disponible en $PY_BIN — RustFS NO sincronizado" >&2
    return 1
  fi
  echo "[$(ts)] == sync RustFS → $KB_RUSTFS_ENDPOINT bucket=$KB_RUSTFS_BUCKET =="
  if "$PY_BIN" - "$BACKUP_DIR" "$KB_RUSTFS_ENDPOINT" "$KB_RUSTFS_KEY" \
        "$KB_RUSTFS_SECRET" "$KB_RUSTFS_BUCKET" "$KEEP_DAYS" <<'PY' 2>>"$LOG_FILE"
import boto3, urllib3, os, sys, glob
from datetime import datetime, timezone, timedelta
from botocore.config import Config
from boto3.s3.transfer import TransferConfig
# RustFS devuelve 503 (ServiceUnavailable) con partes multipart concurrentes: de una en una
TC = TransferConfig(multipart_threshold=8*1024*1024, multipart_chunksize=8*1024*1024, max_concurrency=1)
urllib3.disable_warnings()
backup_dir, endpoint, key, secret, bucket, keep_days = sys.argv[1:7]
s3 = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=key,
                  aws_secret_access_key=secret,
                  config=Config(signature_version="s3v4", connect_timeout=10,
                                read_timeout=300, retries={"max_attempts": 2}),
                  verify=False)
try:
    s3.head_bucket(Bucket=bucket)
except Exception:
    s3.create_bucket(Bucket=bucket)
    print(f"created bucket {bucket}")

existentes = {}
for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
    for obj in page.get("Contents", []):
        existentes[obj["Key"]] = obj["Size"]

subidos = 0
for f in sorted(glob.glob(os.path.join(backup_dir, "agentmesh-*.sql.gz"))):
    key_name = os.path.basename(f)
    size = os.path.getsize(f)
    if existentes.get(key_name) == size:
        print(f"skip {key_name} (ya en bucket)")
        continue
    s3.upload_file(f, bucket, key_name, Config=TC)
    print(f"uploaded {key_name} ({size} bytes)")
    subidos += 1

cutoff = datetime.now(timezone.utc) - timedelta(days=int(keep_days))
deleted = 0
for obj in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
    if obj["LastModified"] < cutoff:
        s3.delete_object(Bucket=bucket, Key=obj["Key"])
        deleted += 1
print(f"subidos: {subidos} · cleaned {deleted} old backup(s)")
PY
  then
    echo "[$(ts)]    ✓ RustFS sync OK"
  else
    echo "[$(ts)]    ⚠️ sync RustFS FALLÓ (detalle en $LOG_FILE)" >&2
    return 1
  fi
}

sync_rustfs
echo "[$(ts)] == fin =="
