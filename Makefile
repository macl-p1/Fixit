DOCKER_GID ?= $(shell stat -c %g /var/run/docker.sock 2>/dev/null || echo 999)
export DOCKER_GID
# The frontend container writes node_modules/.next into the repo: run it as you.
UID := $(shell id -u)
GID := $(shell id -g)
export UID GID
COMPOSE := docker compose -f infra/docker-compose.yml --env-file .env
BACKEND := cd backend &&
UV := uv run
# Node runs in a container, so nothing needs installing on the host.
FE_RUN := docker run --rm -u $(UID):$(GID) -e HOME=/tmp -e npm_config_cache=/tmp/.npm \
	-e npm_config_update_notifier=false -e NEXT_TELEMETRY_DISABLED=1 \
	-v $(CURDIR):/repo -w /repo/frontend node:22-alpine

.DEFAULT_GOAL := help
.PHONY: help env up up-gvisor runner-key down logs ps migrate makemigrations shell superuser test test-docker test-docker-runsc sandbox-host-check lint-sh lint fmt openapi eval investigate sandbox-image smee fe-install fe-types fe-lint fe-test fe-build

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

env: ## Create .env from .env.example if missing, and generate any missing local secrets
	@test -f .env || cp .env.example .env
	@python3 -I scripts/gen_secrets.py .env

up: env ## Start the dev stack (postgres, redis, api, workers, sandbox-runner, frontend on :3000)
	$(COMPOSE) up -d --build --remove-orphans
	@$(MAKE) --no-print-directory runner-key

up-gvisor: env ## Like `up`, but sandbox containers run under gVisor (runsc) and require it
	@docker info --format '{{json .Runtimes}}' | grep -q '"runsc"' || \
		{ echo "up-gvisor: Docker has no runsc runtime registered (see phase-6.3-s0-results.md)" >&2; exit 1; }
	SANDBOX_RUNTIME=runsc SANDBOX_REQUIRED_RUNTIME=runsc $(COMPOSE) up -d --build --remove-orphans
	@$(MAKE) --no-print-directory runner-key

runner-key: ## Create the dev sandbox-runner key in .runner.env (once, never printed) and restart the runner
	@test -s .runner.env || sh scripts/dev_runner_key.sh "$(COMPOSE)"

down: ## Stop the dev stack
	$(COMPOSE) down

logs: ## Tail dev stack logs
	$(COMPOSE) logs -f --tail=100

ps: ## Show dev stack status
	$(COMPOSE) ps

migrate: ## Apply migrations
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

PROXY_IMAGE ?= buildfix-egress-proxy:latest

sandbox-image: ## Build the sandbox runner image and the sandbox egress proxy image
	docker build -t $(SANDBOX_IMAGE) sandbox-images/python3.12
	docker build -t $(PROXY_IMAGE) sandbox-images/egress-proxy

test-docker: sandbox-image ## Run Docker sandbox integration and escape tests
	$(BACKEND) $(UV) pytest -m docker -v

test-docker-runsc: sandbox-image ## The same Docker tests with runner containers under gVisor (runsc)
	$(BACKEND) BUILDFIX_TEST_RUNTIME=runsc $(UV) pytest -m docker -v

# On the sandbox host only, as root, after infra/host/sandbox/setup.sh. SANDBOX_HOST_CHECK_TARGETS
# (host:port,...) names the RDS, ElastiCache and app-host addresses that must stay unreachable.
sandbox-host-check: sandbox-image ## On the sandbox host (root): containment suite + Docker escape tests under runsc
	$(BACKEND) BUILDFIX_SANDBOX_HOST_CHECK=1 BUILDFIX_TEST_RUNTIME=runsc $(UV) pytest -m "sandbox_host or docker" -v

# Every project shell script. ShellCheck runs locally if installed, else from its image (pinned).
SH_SCRIPTS := infra/host/sandbox/setup.sh infra/host/sandbox/files/buildfix-sandbox-firewall \
	infra/host/sandbox/files/buildfix-sandbox-runner-up infra/host/sandbox/files/buildfix-sandbox-sweep \
	scripts/dev_runner_key.sh backend/tests/sandbox_host/netns_firewall.sh
SHELLCHECK_IMAGE := koalaman/shellcheck:stable@sha256:c9a9cafadb136460fb5a362f6d111427486be1762adb3493d80a56a53c1cc00f
SHELLCHECK := $(shell command -v shellcheck 2>/dev/null || echo docker run --rm -v "$(CURDIR)":/mnt:ro -w /mnt $(SHELLCHECK_IMAGE))

lint-sh: ## ShellCheck every project shell script (local shellcheck, else its Docker image)
	$(SHELLCHECK) -x $(SH_SCRIPTS)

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

fe-install: ## Install frontend packages (npm ci, install scripts disabled)
	$(FE_RUN) npm ci --ignore-scripts --no-audit --no-fund

fe-types: ## Regenerate frontend API types from backend/openapi.yaml
	$(FE_RUN) npm run -s gen:api

fe-lint: ## Frontend ESLint + TypeScript check
	$(FE_RUN) sh -c "npx eslint . && npx tsc --noEmit"

fe-test: ## Frontend unit and component tests (Vitest)
	$(FE_RUN) npx vitest run

fe-build: ## Production build of the frontend
	$(FE_RUN) npx next build
