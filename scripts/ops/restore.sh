#!/usr/bin/env bash
# DeepRAG v1.1 restore into the production compose stack.
# Usage: RESTORE_CONFIRM=YES bash scripts/ops/restore.sh /path/to/20261224T....tar.gz[.gpg]
#        (or pass an extracted backup directory containing mysql.sql/qdrant.snapshot/objects.tar.gz)
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
if [ "${RESTORE_CONFIRM:-}" != "YES" ]; then
  echo "Refusing to overwrite data: set RESTORE_CONFIRM=YES for a tested restore." >&2
  exit 1
fi
SRC="${1:?usage: restore.sh <backup .tar.gz[.gpg]|directory>}"
ENV_FILE="${ENV_FILE:-$ROOT/.env.production}"
COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$ROOT/docker-compose.prod.yml")
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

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

echo "[restore] objects volume"
"${COMPOSE[@]}" run --rm --no-deps -T api sh -lc 'rm -rf /data/objects/* && tar -C /data -xzf -' < "$DATA/objects.tar.gz"

echo "[restore] clear optional Redis cache (authoritative epoch is in MySQL)"
"${COMPOSE[@]}" exec -T redis sh -lc 'redis-cli --no-auth-warning -a "$REDIS_PASSWORD" FLUSHALL' >/dev/null

echo "[restore] start API + worker + web + Caddy"
"${COMPOSE[@]}" up -d api worker web caddy >/dev/null
base="$("${COMPOSE[@]}" config 2>/dev/null | awk '/PUBLIC_BASE_URL:/{print $2; exit}')"
if [ -n "$base" ] && [ "$base" != "null" ]; then
  for _ in $(seq 1 60); do
    if curl -fsS "$base/health/ready" >/dev/null 2>&1; then echo "[restore] health ready: $base"; exit 0; fi
    sleep 2
  done
  echo "[restore] data restored but readiness did not become healthy in 120s" >&2
  exit 1
fi
echo "[restore] data restored; verify PUBLIC_BASE_URL/health/ready manually"
