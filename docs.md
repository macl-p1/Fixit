# BuildFix AI — Build log

One entry per phase: what was built, what changed from [SPEC.md](SPEC.md) / [PLAN.md](PLAN.md), and what's new. Newest first.

---

## Phase 0 — Scaffolding & dev environment (2026-12-20)

### What was done
- Created the git repo (`main` branch) with `.gitignore`, `.editorconfig`, `.env.example`, `README.md`.
- Set up the Django backend in `backend/` using `uv`, on Python 3.12 (uv downloads 3.12 itself, so the system Python doesn't matter).
- Settings split into `config/settings/{base,dev,test,prod}.py`. All values come from env vars via `django-environ`; `.env` at the repo root is read automatically.
- Celery app (`config/celery.py`) with two queues, `agent` and `sandbox`. Tasks named `agent.*` / `sandbox.*` are routed automatically. Defaults: `acks_late`, re-queue if a worker dies, prefetch 1.
- Health endpoint `GET /api/v1/health/` (no auth): checks the DB and returns `{"status": "ok", "database": "ok"}`, or 503.
- Smoke-test Celery tasks `agent.ping` and `sandbox.ping`.
- Docker dev stack (`infra/docker-compose.yml`): postgres 16, redis 7, `api` (runserver, port 8000), `agent-worker` (queue `agent`), `sandbox-worker` (queue `sandbox`, the only service with the Docker socket).
- `backend/Dockerfile`: one image for API and workers; runs as non-root uid 10001 (except the dev sandbox-worker, which needs root for the Docker socket).
- `Makefile` with `help, up, down, logs, ps, migrate, makemigrations, shell, superuser, test, lint, fmt, openapi, eval` (`eval` is a stub until Phase 2).
- Pre-commit config: whitespace/YAML/TOML checks, private-key detection, ruff, mypy.
- GitHub Actions CI (`.github/workflows/ci.yml`): ruff, format check, mypy, migration check and pytest against a Postgres service.
- OpenAPI schema generation: `make openapi` writes `backend/openapi.yaml`; `/api/schema/` serves it live.

### Verified
- `make test`: 5 passed (SQLite and Postgres).
- `ruff check`, `ruff format --check`, `mypy --strict` (django-stubs): clean.
- `make up` → `make migrate` → `curl localhost:8000/api/v1/health/` returns `{"status":"ok","database":"ok"}`.
- `agent.ping` and `sandbox.ping` both return `pong` through Redis to the real workers.
- `makemigrations --check`: no missing migrations.

### What changed from the plan/spec
- **LLM provider is now OpenAI** (official `openai` SDK, Responses API; model from `BUILDFIX_LLM_MODEL`, default `gpt-5`). SPEC D9, §3.2, §5.8, CLAUDE.md and PLAN.md were updated. Nodes will only use the provider-neutral `LLMClient` interface, so another provider can be added later.
- **Custom `User` model pulled forward from Phase 1.** Django can't switch `AUTH_USER_MODEL` after the first migration, so `apps/accounts` (email login, no username, Argon2 hashing) is already in migration `0001`.
- **Added `apps/core`** (not in the original layout) for the health endpoint and smoke tasks.
- **Frontend service not in compose yet.** It comes with the Next.js app in Phase 5.
- Tests use in-memory SQLite unless `DATABASE_URL` is set, so `make test` works without Docker; CI runs them on Postgres.

### New
- **Dependencies:** django 5.2, djangorestframework, drf-spectacular, django-environ, argon2-cffi, psycopg 3, celery[redis], redis, langgraph, langgraph-checkpoint-postgres, openai, pydantic, httpx, pyjwt[crypto], docker, gunicorn, django-stubs-ext (needed for typed generic admin classes at runtime).
- **Dev dependencies:** pytest, pytest-django, factory-boy, respx, ruff, mypy, django-stubs, djangorestframework-stubs, celery-types, pre-commit.
- **Env vars** (`.env.example`): `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `DATABASE_URL`, `REDIS_URL`, `OPENAI_API_KEY`, `BUILDFIX_LLM_MODEL`, plus GitHub App placeholders for Phase 3.
- **Local tooling:** `uv` installed for the user at `~/.local/bin/uv` (a venv under `~/.local/share/uv-tool`).

### Next: Phase 1
Organizations and membership, org-scoped permissions, the remaining data models, the status state machine, and the auth API.
