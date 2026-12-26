#!/usr/bin/env bash
# DeepRAG v1.1 restore into the production compose stack.
# Usage: RESTORE_CONFIRM=YES bash scripts/ops/restore.sh /path/to/20261224T....tar.gz[.gpg]
#        (or pass an extracted backup directory containing mysql.sql/qdrant.snapshot/objects.tar.gz)
set -Eeuo pipefail
# Keep container-side paths intact when run from Git-Bash/MSYS on Windows.
export MSYS_NO_PATHCONV=1
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
if [ "${RESTORE_CONFIRM:-}" != "YES" ]; then
  echo "Refusing to overwrite data: set RESTORE_CONFIRM=YES for a tested restore." >&2
  exit 1
fi
SRC="${1:?usage: restore.sh <backup .tar.gz[.gpg]|directory>}"
ENV_FILE="${ENV_FILE:-$ROOT/.env.production}"
COMPOSE_FILE="$ROOT/docker-compose.prod.yml"
if command -v cygpath >/dev/null 2>&1; then
  # Docker Desktop for Windows needs Windows-style paths for host-side files.
  COMPOSE_FILE="$(cygpath -m "$COMPOSE_FILE")"
  ENV_FILE="$(cygpath -m "$ENV_FILE")"
  SRC="$(cygpath -u "$SRC")"
fi
COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE")
WORK="$(mktemp -d)"
RESTORE_COMPLETE=0
on_exit() {
  rc=$?
  rm -rf "$WORK"
  if [ "$rc" -ne 0 ] && [ "$RESTORE_COMPLETE" != "1" ]; then
    echo "[restore] FAILED: the stack may be stopped and data may be partially restored (rc=$rc)." >&2
    echo "[restore] Fix the cause, then re-run this same restore command; do not serve traffic until it succeeds." >&2
  fi
}
trap on_exit EXIT

if [ -d "$SRC" ]; then
  DATA="$SRC"
elif [[ "$SRC" == *.gpg ]]; then
  command -v gpg >/dev/null 2>&1 || { echo "gpg required to decrypt $SRC" >&2; exit 1; }
  gpg --batch --yes --decrypt "$SRC" > "$WORK/backup.tar.gz"
  tar -C "$WORK" -xzf "$WORK/backup.tar.gz"
  DATA="$(find "$WORK" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
else
  tar -C "$WORK" -xzf "$SRC"
  DATA="$(find "$WORK" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
fi
for f in mysql.sql qdrant.snapshot objects.tar.gz SHA256SUMS; do
  [ -f "$DATA/$f" ] || { echo "backup is missing $f" >&2; exit 1; }
done
( cd "$DATA" && sha256sum -c SHA256SUMS )

echo "[restore] stop public entry + API + worker"
"${COMPOSE[@]}" stop caddy api worker >/dev/null 2>&1 || true

echo "[restore] MySQL"
"${COMPOSE[@]}" exec -T mysql sh -lc \
  'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"' < "$DATA/mysql.sql"

echo "[restore] Qdrant snapshot upload"
"${COMPOSE[@]}" run --rm --no-deps -T api python -m src.ops.qdrant_backup restore < "$DATA/qdrant.snapshot"

echo "[restore] ensure object volume ownership for non-root api/worker (uid 10001)"
"${COMPOSE[@]}" run --rm --no-deps -T --user 0:0 api sh -lc \
  'mkdir -p /data/objects && chown -R 10001:10001 /data/objects'

echo "[restore] objects volume"
"${COMPOSE[@]}" run --rm --no-deps -T api sh -lc 'rm -rf /data/objects/* && tar -C /data -xzf -' < "$DATA/objects.tar.gz"

echo "[restore] clear optional Redis cache (authoritative epoch is in MySQL)"
"${COMPOSE[@]}" exec -T redis sh -lc 'redis-cli --no-auth-warning -a "$REDIS_PASSWORD" FLUSHALL' >/dev/null

echo "[restore] start API + worker + web + Caddy"
"${COMPOSE[@]}" up -d api worker web caddy >/dev/null
# Check readiness from inside the API container: the host may not be able to
# resolve a staging domain or trust the local/test CA, while the container
# always reaches the API over loopback.
for _ in $(seq 1 60); do
  if "${COMPOSE[@]}" exec -T api python -c \
    "import sys,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=5); sys.exit(0 if r.status == 200 else 1)" \
    >/dev/null 2>&1; then
    echo "[restore] health ready (container loopback)"
    RESTORE_COMPLETE=1
    exit 0
  fi
  sleep 2
done
echo "[restore] data restored but readiness did not become healthy in 120s" >&2
exit 1
