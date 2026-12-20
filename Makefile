DOCKER_GID ?= $(shell stat -c %g /var/run/docker.sock 2>/dev/null || echo 999)
export DOCKER_GID
COMPOSE := docker compose -f infra/docker-compose.yml --env-file .env
BACKEND := cd backend &&
UV := uv run

.DEFAULT_GOAL := help
.PHONY: help env up down logs ps migrate makemigrations shell superuser test test-docker lint fmt openapi eval investigate sandbox-image smee

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

env: ## Create .env from .env.example if missing
	@test -f .env || cp .env.example .env

up: env ## Start the dev stack (postgres, redis, api, worker, beat, sandbox-worker)
	$(COMPOSE) up -d --build --remove-orphans

down: ## Stop the dev stack
	$(COMPOSE) down

logs: ## Tail dev stack logs
	$(COMPOSE) logs -f --tail=100

ps: ## Show dev stack status
	$(COMPOSE) ps

migrate: ## Apply database migrations (in the api container)
	$(COMPOSE) exec api python manage.py migrate

makemigrations: ## Create migrations (in the api container)
	$(COMPOSE) exec api python manage.py makemigrations

shell: ## Django shell (in the api container)
	$(COMPOSE) exec api python manage.py shell

superuser: ## Create an admin user (in the api container)
	$(COMPOSE) exec api python manage.py createsuperuser

test: ## Run backend tests (no network; SQLite unless DATABASE_URL is set)
	$(BACKEND) $(UV) pytest

SANDBOX_IMAGE ?= buildfix-sandbox:py3.12

sandbox-image: ## Build the sandbox runner image (buildfix-sandbox:py3.12)
	docker build -t $(SANDBOX_IMAGE) sandbox-images/python3.12

test-docker: sandbox-image ## Run Docker sandbox integration and escape tests
	$(BACKEND) $(UV) pytest -m docker -v

lint: ## ruff check + format check + mypy
	$(BACKEND) $(UV) ruff check . && $(UV) ruff format --check . && $(UV) mypy .

fmt: ## Auto-format and auto-fix lint
	$(BACKEND) $(UV) ruff format . && $(UV) ruff check --fix .

openapi: ## Write the OpenAPI schema to backend/openapi.yaml
	$(BACKEND) DJANGO_SETTINGS_MODULE=config.settings.test $(UV) python manage.py spectacular --file openapi.yaml --validate

EVAL_DB := /tmp/buildfix-eval.sqlite3

eval: env ## Agent vs evals/fixtures. Dry run by default; ARGS="--yes" makes real OpenAI calls
	$(BACKEND) DATABASE_URL=sqlite:///$(EVAL_DB) DJANGO_SETTINGS_MODULE=config.settings.dev \
		$(UV) python manage.py migrate -v0 && \
		DATABASE_URL=sqlite:///$(EVAL_DB) DJANGO_SETTINGS_MODULE=config.settings.dev \
		$(UV) python manage.py eval_agent $(ARGS)

investigate: ## Investigate a real failed run: make investigate REPO=owner/name RUN=123 ORG=1
	$(COMPOSE) exec api python manage.py investigate_run --repo $(REPO) --run-id $(RUN) --org $(ORG)

smee: ## Relay GitHub webhooks from the smee.io channel in .env (SMEE_URL) to the local API
	@url=$$(grep -E '^SMEE_URL=' .env | cut -d= -f2-); \
	[ -n "$$url" ] || { echo "Set SMEE_URL in .env (create a channel at https://smee.io/new)"; exit 1; }; \
	python3 -I scripts/smee_forward.py "$$url"
