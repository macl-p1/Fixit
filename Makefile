COMPOSE := docker compose -f infra/docker-compose.yml --env-file .env
BACKEND := cd backend &&
UV := uv run

.DEFAULT_GOAL := help
.PHONY: help env up down logs ps migrate makemigrations shell superuser test lint fmt openapi eval

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

env: ## Create .env from .env.example if missing
	@test -f .env || cp .env.example .env

up: env ## Start the dev stack (postgres, redis, api, agent-worker, sandbox-worker)
	$(COMPOSE) up -d --build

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

lint: ## ruff check + format check + mypy
	$(BACKEND) $(UV) ruff check . && $(UV) ruff format --check . && $(UV) mypy .

fmt: ## Auto-format and auto-fix lint
	$(BACKEND) $(UV) ruff format . && $(UV) ruff check --fix .

openapi: ## Write the OpenAPI schema to backend/openapi.yaml
	$(BACKEND) DJANGO_SETTINGS_MODULE=config.settings.test $(UV) python manage.py spectacular --file openapi.yaml --validate

eval: ## Run the agent against evals/fixtures (REAL LLM, costs money) - Phase 2
	@echo "Not implemented yet (Phase 2)."; exit 1
