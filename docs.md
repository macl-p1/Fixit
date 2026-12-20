# BuildFix AI — Build log

One entry per phase: what was built, what changed from [SPEC.md](SPEC.md) / [PLAN.md](PLAN.md), and what's new. Newest first.

---

## Phase 1 — Backend foundation (2026-12-20)

### What was done
- **Spec switched to the lean MVP (SPEC v2).** The owner supplied a simpler spec mid-phase: single EC2 + Docker Compose, no ECS/ALB/NAT/ElastiCache/X-Ray/OpenTelemetry. SPEC.md, PLAN.md, CLAUDE.md, README and the architecture diagram were rewritten to match. The LLM stays OpenAI, per the owner's earlier instruction.
- **Auth API** (`apps/accounts`): `GET /api/auth/csrf/`, `POST register/login/logout`, `GET/PATCH me`. Django session auth with CSRF enforced on login and register too (login-CSRF protection), Argon2 hashing, Django password validators, the same error for an unknown email and a wrong password, and a 10/min rate limit on login/register. Registering creates a personal organization with the user as owner.
- **Organizations** (`apps/organizations`): `Organization`, `OrganizationMember` (owner/admin/developer). Tenancy helpers `scope_to_user()` and `OrgScopedMixin`, so every API queryset is filtered to the user's organizations; other orgs' objects return 404.
- **Models** (SPEC §5.1): `GitHubInstallation`, `Repository`, `Investigation` (with structured root-cause fields `error_type, root_cause, affected_files, explanation, confidence`), `StatusChange`, `ProposedFix` (unified-diff patch, validation status/output/exit code), `PullRequest`, `AgentExecution`. Constraints: one investigation per workflow run, one fix per attempt number, one PR per investigation, unique GitHub IDs.
- **Status machine** (`apps/investigations/status.py`): the 10 statuses from SPEC §7. `transition()` refuses edges that aren't allowed, is compare-and-set (two workers can't both move one investigation), writes a `StatusChange` row for every transition, sets started/completed timestamps, and enforces at most 3 patch attempts.
- **Read APIs**: `/api/repositories/`, `/api/investigations/` (filters `repository`, `status`, `organization`; detail with status history and fixes; `/logs/` with failure logs and agent executions), `/api/pull-requests/`, `/api/dashboard/` (connected repos, totals, successful/failed/in-progress, PRs, recent activity). Cursor pagination, newest first.
- **Django admin** for every model; investigation status is read-only there.
- Redis-backed cache (for rate-limit counters) in dev/prod; in-memory cache in tests.

### Verified
- 158 tests pass on SQLite and on Postgres. They were written test-first (TDD skill) and cover every allowed and forbidden status edge, the retry limit, a stale concurrent transition, CSRF enforcement, rate limiting, no account enumeration, cross-org isolation on every endpoint, pagination, and admin pages.
- `ruff`, `mypy --strict` (app code) and `makemigrations --check` are clean. The OpenAPI schema validates with no warnings.
- Live on the Docker stack: migrate → CSRF → register → `/api/dashboard/` and `/api/investigations/` with the session cookie.

### What changed from the plan/spec
- **API base path is `/api/`**, not `/api/v1/`; the health check is now `/api/health/`.
- **Apps renamed and trimmed** to the new spec: `github` → `github_integration`; `PullRequest` moved to `apps/pull_requests`; `apps/dashboard` folded into `investigations`. Removed as overkill for the MVP: `RepositorySettings`, `GitHubAccount`, `WebhookDelivery` (comes back in Phase 4 for webhook idempotency), organization member-management endpoints, the per-org quota, and failure-category enums (replaced by free-text `error_type`).
- **Statuses** now follow SPEC v2 (`fetching_logs, generating_patch, retrying, creating_pr, completed, unable_to_fix`, …), and every transition is persisted as a `StatusChange`.
- **Duplicate rule** is one investigation per workflow run (repository + run ID), not per run attempt.
- **Patches** are unified diffs checked with `git apply --check`, replacing the earlier search/replace design. The model may use **read-only** repo inspection tools.
- `POST /api/investigations/{id}/retry/` moves to Phase 3, where retry logic lives.
- The Compose service `agent-worker` is renamed `worker`.
- Migrations were regenerated from scratch. Nothing had been deployed, and the dev DB only had Phase 0 tables.
- mypy skips `tests/`, because factory_boy factories aren't typed. App code stays strict.
- Pre-commit hooks call `backend/.venv/bin/{ruff,mypy}` directly, so they work without `uv` on PATH.

### New
- **Files:** `apps/{organizations,github_integration,repositories,investigations,pull_requests}/`, `apps/accounts/{services,serializers,views,urls}.py`, `apps/core/pagination.py`, `config/api_urls.py`, `tests/{factories,conftest,test_organizations,test_models,test_status,test_auth_api,test_api,test_admin}.py`.
- **Settings/env:** `BUILDFIX_MAX_PATCH_ATTEMPTS` (3), `BUILDFIX_MIN_CONFIDENCE` (0.5), `AUTH_THROTTLE_RATE` (10/min), Redis `CACHES`, named OpenAPI enums.
- **Skills** vendored in `.claude/skills/`: test-driven-development, systematic-debugging, finishing-a-development-branch (obra/superpowers, MIT) and webapp-testing (anthropics/skills, Apache-2.0).
- No new runtime dependencies.

### Next: Phase 2 (Agent)
LLM client (OpenAI), log redaction and parsing, typed agent state, read-only repo tools, the analysis and patch nodes, LangGraph with a Postgres checkpointer, and fixture repos for evaluation.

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
