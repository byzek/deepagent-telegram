#!/usr/bin/env bash
# Back up / restore everything the stack has accumulated:
#   db.dump               Postgres: conversations, memories, skills, schedules,
#                         egress approvals, metrics (pg_dump custom format)
#   sandbox_workspace.tgz the sandbox's /workspace volume
#   qdrant.tgz            Qdrant storage (only if the qdrant container exists)
#   env                   copy of .env (secrets! the directory is chmod 700)
# Skipped on purpose: valkey (SearXNG cache) and voice_models (re-downloads).
#
#   ./backup.sh                      -> backups/<timestamp>/
#   ./backup.sh restore backups/<timestamp>
set -euo pipefail
cd "$(dirname "$0")"

COMPOSE=(docker compose --profile qdrant --profile voice --profile tor)
DB_CLIENTS=(agent dashboard enforcer)

cid() { "${COMPOSE[@]}" ps -aq "$1" 2>/dev/null | head -1; }

vol_dump() { # service mountpoint outfile
  local c; c=$(cid "$1")
  [ -n "$c" ] || { echo "  skip $1 (no container)"; return; }
  docker run --rm --volumes-from "$c:ro" alpine tar -C "$2" -czf - . > "$3"
  echo "  $1:$2 -> $3 ($(du -h "$3" | cut -f1))"
}

vol_load() { # service mountpoint infile
  [ -f "$3" ] || { echo "  skip $1 (no $(basename "$3") in backup)"; return; }
  local c; c=$(cid "$1")
  [ -n "$c" ] || { echo "  ERROR: no $1 container; run 'make up' first" >&2; exit 1; }
  docker run --rm -i --volumes-from "$c" alpine \
    sh -c "find '$2' -mindepth 1 -delete && tar -C '$2' -xzf -" < "$3"
  echo "  $3 -> $1:$2"
}

backup() {
  local out="backups/$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$out" && chmod 700 "$out"
  echo "→ backing up to $out"
  "${COMPOSE[@]}" exec -T postgres sh -c \
    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --no-owner --no-privileges' > "$out/db.dump"
  echo "  postgres -> $out/db.dump ($(du -h "$out/db.dump" | cut -f1))"
  vol_dump sandbox /workspace "$out/sandbox_workspace.tgz"
  if [ -n "$(cid qdrant)" ]; then
    # Qdrant has no consistent-copy mode for raw storage; pause it briefly.
    "${COMPOSE[@]}" stop qdrant >/dev/null
    vol_dump qdrant /qdrant/storage "$out/qdrant.tgz"
    "${COMPOSE[@]}" start qdrant >/dev/null
  fi
  [ -f .env ] && install -m 600 .env "$out/env"
  echo "✓ done: $out"
}

restore() {
  local src="${1:?usage: $0 restore backups/<timestamp>}"
  [ -f "$src/db.dump" ] || { echo "ERROR: $src/db.dump not found" >&2; exit 1; }
  read -r -p "Overwrite current DB and volumes with $src? [y/N] " ok
  [ "$ok" = y ] || exit 1
  echo "→ stopping DB clients"
  "${COMPOSE[@]}" stop "${DB_CLIENTS[@]}" sandbox qdrant >/dev/null 2>&1 || true
  "${COMPOSE[@]}" up -d postgres >/dev/null
  until "${COMPOSE[@]}" exec -T postgres sh -c 'pg_isready -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"'; do sleep 1; done
  "${COMPOSE[@]}" exec -T postgres sh -c \
    'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-privileges --single-transaction --exit-on-error' < "$src/db.dump"
  echo "  $src/db.dump -> postgres"
  vol_load sandbox /workspace "$src/sandbox_workspace.tgz"
  vol_load qdrant /qdrant/storage "$src/qdrant.tgz"
  [ -f "$src/env" ] && ! cmp -s "$src/env" .env && echo "  note: $src/env differs from .env (not touched)"
  echo "→ restarting (agent re-grants the enforcer role on boot)"
  "${COMPOSE[@]}" start sandbox >/dev/null
  [ -n "$(cid qdrant)" ] && "${COMPOSE[@]}" start qdrant >/dev/null
  "${COMPOSE[@]}" start "${DB_CLIENTS[@]}" >/dev/null
  echo "✓ restored from $src"
}

case "${1:-backup}" in
  backup) backup ;;
  restore) shift; restore "$@" ;;
  *) echo "usage: $0 [backup | restore <dir>]" >&2; exit 1 ;;
esac
