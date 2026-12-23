#!/usr/bin/env bash
# Restore a backup made by scripts/backup.sh into a stack: Postgres into a freshly recreated
# database, the MinIO volume from its tar, then the graph rebuilt from Postgres.
#
#   make restore BACKUP=backups/<timestamp>              # the dev stack; asks to confirm
#   make restore BACKUP=backups/<timestamp> STACK=prod   # the production stack
#   YES=1 ...                                            # no confirmation prompt
#
# Safety: nothing is touched unless (1) the given backup verifies (pg_restore --list, tar -tzf,
# manifest.json) and (2) a fresh safety backup of the current state, made into
# backups/pre-restore-<timestamp>/, verifies too. Any failure before the drop aborts.
set -euo pipefail
cd "$(dirname "$0")/.."

BACKUP=${1:-${BACKUP:-}}
[ -n "$BACKUP" ] || { echo "usage: make restore BACKUP=backups/<timestamp> [STACK=dev|prod]" >&2; exit 2; }
BACKUP=${BACKUP%/}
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
PG_IMAGE=pgvector/pgvector:pg16

abort() { echo "RESTORE ABORTED: $*" >&2; exit 1; }

check_audit() {  # verify-json expected-count: the chain is intact and has exactly that many events
  python3 -c '
import json, sys
v, expected = json.loads(sys.argv[1]), int(sys.argv[2])
if v["ok"] is not True:
    sys.exit("audit chain broken")
if v["checked"] != expected:
    sys.exit("%s audit events, expected %s" % (v["checked"], expected))
' "$1" "$2"
}

verify_backup() {  # dir
  local dir=$1
  [ -f "$dir/manifest.json" ] || abort "$dir/manifest.json is missing"
  python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); assert m["audit_verify"]["ok"] is True' "$dir/manifest.json" \
    || abort "$dir/manifest.json does not parse or records a broken audit chain"
  [ -s "$dir/postgres.dump" ] || abort "$dir/postgres.dump is missing or empty"
  "${COMPOSE[@]}" exec -T postgres pg_restore --list < "$dir/postgres.dump" > /dev/null \
    || abort "pg_restore --list fails on $dir/postgres.dump"
  tar -tzf "$dir/minio.tar.gz" > /dev/null || abort "tar -tzf fails on $dir/minio.tar.gz"
  echo "  verified: $dir (pg_restore --list, tar -tzf, manifest.json)"
}

echo "restore ($STACK) from $BACKUP"
verify_backup "$BACKUP"

if [ "${YES:-}" != 1 ]; then
  printf 'This DROPS the %s database and replaces the MinIO data and the graph. Type the stack name (%s) to continue: ' "$STACK" "$STACK"
  read -r answer
  [ "$answer" = "$STACK" ] || abort "not confirmed"
fi

SAFETY="backups/pre-restore-$(date -u +%Y%m%dT%H%M%SZ)"
echo "safety backup of the current state -> $SAFETY"
STACK=$STACK BACKUP_DIR=$SAFETY scripts/backup.sh > /dev/null || abort "the safety backup failed"
verify_backup "$SAFETY"

expected=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["audit_verify"]["checked"])' "$BACKUP/manifest.json")

echo "stopping the writers (backend, cad-mcp)"
"${COMPOSE[@]}" stop backend cad-mcp

echo "postgres: recreate the database and pg_restore"
"${COMPOSE[@]}" exec -T postgres sh -c 'dropdb -U "$POSTGRES_USER" --if-exists --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
"${COMPOSE[@]}" exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error' < "$BACKUP/postgres.dump"

echo "minio: replace volume ${PROJECT}_miniodata"
BACKUP_ABS=$(cd "$BACKUP" && pwd)
"${COMPOSE[@]}" stop minio
docker run --rm -v "${PROJECT}_miniodata:/data" -v "$BACKUP_ABS:/backup:ro" "$PG_IMAGE" \
  sh -c 'find /data -mindepth 1 -delete && tar xzf /backup/minio.tar.gz -C /data'
"${COMPOSE[@]}" start minio

echo "neo4j: empty the graph (rebuilt from Postgres below)"
"${COMPOSE[@]}" exec -T neo4j sh -c 'cypher-shell -u neo4j -p "${NEO4J_AUTH#neo4j/}" "MATCH (n) DETACH DELETE n"'

echo "starting backend and cad-mcp"
"${COMPOSE[@]}" start backend cad-mcp
for _ in $(seq 1 90); do
  curl -fsS -o /dev/null "$API/api/v1/designs?limit=1" 2>/dev/null && break
  sleep 2
done
curl -fsS -o /dev/null "$API/api/v1/designs?limit=1" || abort "the backend did not come back at $API"

# The restored audit chain, before anything new is written: same length as at backup time.
verify=$(curl -fsS "$API/api/v1/audit/verify")
echo "audit verify after the restore: $verify (backup recorded $expected events)"
check_audit "$verify" "$expected" \
  || abort "post-restore check failed (the safety backup is in $SAFETY)"

echo "graph: rebuild every design version from Postgres (each build appends one graph.design.built event)"
built=$(API=$API python3 - <<'PY'
import json, os, urllib.request
api = os.environ["API"]
def call(method, path):
    req = urllib.request.Request(api + path, method=method, headers={"X-Actor": "restore", "X-Actor-Type": "system"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)
built = 0
for d in call("GET", "/api/v1/designs?limit=200"):
    offset = 0
    while True:
        page = call("GET", f"/api/v1/designs/{d['id']}/versions?limit=200&offset={offset}")
        for v in sorted(page, key=lambda v: v["version"]):
            call("POST", f"/api/v1/graph/rebuild?design_id={d['id']}&version={v['version']}")
            built += 1
        if len(page) < 200:
            break
        offset += 200
print(built)
PY
)
echo "  rebuilt $built design versions"

verify=$(curl -fsS "$API/api/v1/audit/verify")
echo "audit verify after the graph rebuild: $verify (expected $expected + $built)"
check_audit "$verify" "$((expected + built))" \
  || abort "post-rebuild check failed (the safety backup is in $SAFETY)"
echo "restore done (safety backup of the previous state: $SAFETY)"
