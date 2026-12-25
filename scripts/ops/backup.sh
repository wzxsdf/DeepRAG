#!/usr/bin/env bash
# DeepRAG v1.1 consistent single-node backup.
# Usage (Linux host with Docker Compose v2): bash scripts/ops/backup.sh
# Optional env: ENV_FILE, BACKUP_DIR, BACKUP_RETENTION_DAYS, BACKUP_ENCRYPTION_RECIPIENT,
#               BACKUP_OFFSITE_CMD, BACKUP_REQUIRE_OFFSITE=1.
set -Eeuo pipefail
# Git-Bash/MSYS on Windows rewrites POSIX-looking arguments (e.g. container
# paths like /data or tar's "-f -") before docker sees them.  Unused on Linux.
export MSYS_NO_PATHCONV=1

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
ENV_FILE="${ENV_FILE:-$ROOT/.env.production}"
COMPOSE_FILE="$ROOT/docker-compose.prod.yml"
BACKUP_DIR="${BACKUP_DIR:-$ROOT/backups}"
if command -v cygpath >/dev/null 2>&1; then
  # Docker Desktop for Windows needs Windows-style paths; the MSYS tar/date
  # tools we use on the host need POSIX paths (GNU tar reads "E:\..." as a
  # remote archive).
  COMPOSE_FILE="$(cygpath -m "$COMPOSE_FILE")"
  ENV_FILE="$(cygpath -m "$ENV_FILE")"
  BACKUP_DIR="$(cygpath -u "$BACKUP_DIR")"
fi
COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE")
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$BACKUP_DIR/$STAMP"
mkdir -p "$OUT"
chmod 700 "$BACKUP_DIR" "$OUT"

stopped=0
restore_services() {
  if [ "$stopped" = 1 ]; then
    "${COMPOSE[@]}" start caddy api worker >/dev/null 2>&1 || true
  fi
}
backup_exit() {
  rc=$?
  restore_services || true
  if [ "$rc" -eq 0 ]; then
    # A later success clears the failure marker so the alert stops.
    rm -f "$BACKUP_DIR/last_failure.json" 2>/dev/null || true
  else
    printf '{"failed_at":"%s","exit_code":%s}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$rc" \
      > "$BACKUP_DIR/last_failure.json" 2>/dev/null || true
    echo "[backup] FAILED (exit $rc); recorded $BACKUP_DIR/last_failure.json" >&2
  fi
}
trap backup_exit EXIT

echo "[backup] stopping public entry + API + worker for a consistent snapshot"
"${COMPOSE[@]}" stop caddy api worker >/dev/null
stopped=1

echo "[backup] MySQL logical dump"
"${COMPOSE[@]}" exec -T mysql sh -lc \
  'exec mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --quick --routines --triggers "$MYSQL_DATABASE"' \
  > "$OUT/mysql.sql"

echo "[backup] Qdrant native snapshot"
"${COMPOSE[@]}" run --rm --no-deps -T api python -m src.ops.qdrant_backup create \
  > "$OUT/qdrant.snapshot"

echo "[backup] object volume archive"
# Use sh -lc so Git-Bash/MSYS on Windows does not rewrite the container-side
# /data path into a host path.
"${COMPOSE[@]}" run --rm --no-deps -T api sh -lc 'tar -C /data -czf - objects' \
  > "$OUT/objects.tar.gz"

git_ref="$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
cat > "$OUT/manifest.json" <<EOF
{"created_at":"${STAMP}","git_commit":"${git_ref}","backup_version":1,
 "contains":["mysql.sql","qdrant.snapshot","objects.tar.gz","SHA256SUMS"]}
EOF
( cd "$OUT" && sha256sum mysql.sql qdrant.snapshot objects.tar.gz > SHA256SUMS )

if [ -n "${BACKUP_ENCRYPTION_RECIPIENT:-}" ]; then
  if ! command -v gpg >/dev/null 2>&1; then
    echo "[backup] BACKUP_ENCRYPTION_RECIPIENT set but gpg is not installed" >&2
    exit 1
  fi
  FINAL="$BACKUP_DIR/$STAMP.tar.gz.gpg"
  tar -C "$BACKUP_DIR" -czf - "$STAMP" \
    | gpg --batch --yes --trust-model always --encrypt --recipient "$BACKUP_ENCRYPTION_RECIPIENT" --output "$FINAL"
  rm -rf "$OUT"
else
  FINAL="$BACKUP_DIR/$STAMP.tar.gz"
  tar -C "$BACKUP_DIR" -czf "$FINAL" "$STAMP"
  rm -rf "$OUT"
fi

if [ -n "${BACKUP_OFFSITE_CMD:-}" ]; then
  echo "[backup] offsite hook"
  read -r -a OFFSITE <<< "$BACKUP_OFFSITE_CMD"
  "${OFFSITE[@]}" "$FINAL"
elif [ "${BACKUP_REQUIRE_OFFSITE:-0}" = "1" ]; then
  echo "[backup] BACKUP_REQUIRE_OFFSITE=1 but BACKUP_OFFSITE_CMD is empty" >&2
  exit 1
fi

sha="$(sha256sum "$FINAL" | awk '{print $1}')"
printf '{"completed_at":"%s","archive":"%s","sha256":"%s"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$FINAL" "$sha" \
  > "$BACKUP_DIR/last_success.json"
chmod 600 "$BACKUP_DIR/last_success.json"
retention="${BACKUP_RETENTION_DAYS:-14}"
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name '*.tar.gz' -o -name '*.tar.gz.gpg' \) -mtime +"$retention" -delete
echo "[backup] OK: $FINAL"
