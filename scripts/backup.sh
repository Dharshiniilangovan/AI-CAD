#!/usr/bin/env bash
# Back up Postgres (pg_dump, custom format = compressed) and the MinIO data volume into
# backups/<UTC timestamp>/, with a manifest. Neo4j is not backed up: the graph is rebuilt from
# Postgres after a restore (scripts/restore.sh).
#
#   make backup                      # the dev stack (docker-compose.yml)
#   make backup STACK=prod           # the production stack (docker-compose.prod.yml, .env.production)
#   BACKUP_DIR=backups/x scripts/backup.sh
set -euo pipefail
cd "$(dirname "$0")/.."

STACK=${STACK:-dev}
if [ "$STACK" = prod ]; then
  PROD_ENV=${PROD_ENV:-.env.production}
  COMPOSE=(docker compose -f docker-compose.prod.yml --env-file "$PROD_ENV")
  PROJECT=ai-cad-prod
  PROD_HTTP_PORT=$(grep -E '^PROD_HTTP_PORT=' "$PROD_ENV" | cut -d= -f2 || true)
  API=${API:-http://localhost:${PROD_HTTP_PORT:-8080}}
elif [ "$STACK" = dev ]; then
  COMPOSE=(docker compose)
  PROJECT=ai-cad
  API=${API:-http://localhost:8000}
else
  echo "STACK must be dev or prod (got '$STACK')" >&2
  exit 2
fi
PG_IMAGE=pgvector/pgvector:pg16   # already used by both stacks; it has tar (the MinIO image has not)

OUT=${BACKUP_DIR:-backups/$(date -u +%Y%m%dT%H%M%SZ)}
mkdir -p "$OUT"
OUT_ABS=$(cd "$OUT" && pwd)
echo "backup ($STACK) -> $OUT"

# The audit chain and its length at the time of the dump (the restore checks it again).
verify=$(curl -fsS "$API/api/v1/audit/verify")
echo "  audit verify: $verify"

echo "  postgres: pg_dump -Fc"
"${COMPOSE[@]}" exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$OUT/postgres.dump"
counts=$("${COMPOSE[@]}" exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "
  select json_build_object(
    '"'"'alembic_revision'"'"', (select version_num from alembic_version),
    '"'"'audit_events'"'"', (select count(*) from audit_events),
    '"'"'designs'"'"', (select count(*) from designs),
    '"'"'design_versions'"'"', (select count(*) from design_versions),
    '"'"'artifacts'"'"', (select count(*) from artifacts),
    '"'"'agents'"'"', (select count(*) from agents),
    '"'"'orchestrator_runs'"'"', (select count(*) from orchestrator_runs))"')

echo "  minio: tar of volume ${PROJECT}_miniodata"
docker run --rm -v "${PROJECT}_miniodata:/data:ro" -v "$OUT_ABS:/backup" "$PG_IMAGE" \
  tar czf /backup/minio.tar.gz -C /data .

python3 - "$OUT/manifest.json" "$STACK" "$verify" "$counts" <<'PY'
import json, sys, datetime
path, stack, verify, counts = sys.argv[1:]
json.dump({
    "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    "stack": stack,
    "audit_verify": json.loads(verify),
    "counts": json.loads(counts),
    "files": ["postgres.dump", "minio.tar.gz"],
}, open(path, "w"), indent=2)
PY
ls -l "$OUT"
echo "backup done: $OUT"
