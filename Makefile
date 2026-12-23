.PHONY: up down logs test migrate

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f

test:
	docker compose exec backend pytest -q

migrate:
	docker compose exec backend alembic upgrade head

# ------------------------------------------------------------------ production (docker-compose.prod.yml)
# PROD_ENV is the env file with the real credentials (copy .env.production.example).
PROD_ENV ?= .env.production
PROD = docker compose -f docker-compose.prod.yml --env-file $(PROD_ENV)

.PHONY: prod-up prod-down prod-logs pull-models backup restore e2e

prod-up:
	@test -f $(PROD_ENV) || { echo "$(PROD_ENV) is missing: cp .env.production.example $(PROD_ENV) and set real passwords"; exit 1; }
	@$(PROD) up -d --build --wait || { echo; $(PROD) logs --no-log-prefix preflight 2>/dev/null | grep -i preflight; exit 1; }
	@$(PROD) ps

prod-down:
	$(PROD) down

prod-logs:
	$(PROD) logs -f

# Ollama runs on the host, not in Compose.
pull-models:
	ollama pull qwen3:8b
	ollama pull qwen3:4b
	ollama pull nomic-embed-text

# make backup [STACK=prod]  ->  backups/<UTC timestamp>/{postgres.dump,minio.tar.gz,manifest.json}
backup:
	STACK=$(or $(STACK),dev) PROD_ENV=$(PROD_ENV) scripts/backup.sh

# make restore BACKUP=backups/<timestamp> [STACK=prod] [YES=1]
restore:
	@test -n "$(BACKUP)" || { echo "usage: make restore BACKUP=backups/<timestamp> [STACK=dev|prod]"; exit 2; }
	STACK=$(or $(STACK),dev) PROD_ENV=$(PROD_ENV) YES=$(YES) scripts/restore.sh $(BACKUP)

# End-to-end suite against the running DEV stack over HTTP, with the real models. Runs in a one-off
# container from the backend image; the Docker socket lets the restart scenario restart the backend.
e2e:
	docker compose run --rm --no-deps -v /var/run/docker.sock:/var/run/docker.sock \
		backend pytest -m e2e tests/e2e -v -rA
