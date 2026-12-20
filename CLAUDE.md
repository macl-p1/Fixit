# CLAUDE.md — BuildFix AI

BuildFix AI diagnoses failed GitHub Actions runs, generates a minimal fix, validates it in a Docker sandbox, and opens a PR for human review. Full spec: [SPEC.md](SPEC.md). Build plan and current phase: [PLAN.md](PLAN.md). Per-phase changelog: [docs.md](docs.md).

Read SPEC.md §5 (agent), §6 (sandbox) and §8 (security) before touching the agent, sandbox, GitHub or webhook code.

## Repository layout

```
backend/                Django project (uv-managed)
  config/               settings (base/dev/test/prod), urls, celery app, asgi/wsgi
  apps/
    accounts/           custom User (email login), auth endpoints
    organizations/      Organization, OrganizationMember, permissions/tenancy helpers
    github/             GitHub App client, JWT/installation tokens, install flow, webhooks
    repositories/       Repository, RepositorySettings, sync
    core/               health endpoint, smoke-test Celery tasks
    investigations/     Investigation, ProposedFix, PullRequest, AgentExecution, API, status machine
    dashboard/          stats endpoint
  agent/                LangGraph workflow (no Django views here)
    graph.py            graph wiring + conditional edges
    nodes/              one module per node (fetch_logs, analyze_logs, gather_context, reproduce, ...)
    llm/                LLMClient protocol, OpenAI adapter, fake client for tests
    prompts/            prompt templates (versioned, plain text)
    guards.py           patch guards (SPEC §5.5)
    redact.py           secret redaction (SPEC §8.3)
    schemas.py          Pydantic models for LLM structured output
  sandbox/              sandbox executor client + workspace prep (runs on sandbox workers)
  tests/
sandbox-images/         Dockerfiles for the per-Python-version runner images
frontend/               Next.js (App Router, TypeScript)
evals/fixtures/         seeded-failure Python repos used by `make eval`
infra/                  docker-compose (dev), Terraform (AWS)
```

## Commands

Run from the repo root unless noted. `make help` lists everything. Needs Docker, make and `uv` on PATH.

```bash
make up            # docker compose: postgres, redis, api, agent-worker, sandbox-worker (creates .env)
make down / logs / ps
make shell         # Django shell in the api container
make test          # backend pytest (SQLite unless DATABASE_URL set; fake LLM, mocked GitHub; no network)
make lint          # ruff check + ruff format --check + mypy (backend); eslint + tsc (frontend)
make fmt           # ruff format + ruff check --fix; prettier
make migrate       # manage.py migrate inside the api container
make eval          # run agent against evals/fixtures (REAL LLM + sandbox; costs money — ask first)
make openapi       # regenerate backend/openapi.yaml (frontend types from Phase 5)
```

Backend only: `cd backend && uv run pytest path/to/test.py -k name`.

## Non-negotiable invariants

These come from SPEC §8.1. A change that weakens one is wrong even if tests pass.

1. **Never run repo code, tests, or model-suggested commands outside the sandbox.** The API and agent workers never `subprocess` user content. Only `backend/sandbox/` talks to Docker, and only on the `sandbox` Celery queue.
2. **Tokens never leave the GitHub client.** Installation tokens and the App private key must not be passed to prompts, logged, stored in the DB, put in exceptions, sent to Langfuse, or mounted into containers. Pass repo identifiers around, not tokens.
3. **The LLM gets no side-effecting tools.** LLM calls return Pydantic-validated data; deterministic code decides what happens next. Don't add tool-use that lets the model call GitHub, Docker, or the filesystem.
4. **Never merge, never push to an existing branch.** Only create `buildfix/<investigation-id>-<short-sha>` branches.
5. **Every patch goes through `agent/guards.py` and sandbox validation before a PR.** Don't add bypasses, even for tests (use the fake sandbox instead).
6. **All logs/test output pass through `agent/redact.py`** before reaching the LLM, DB, or traces.
7. **Tenant isolation:** every queryset in a view goes through the org-scoping helper in `apps/organizations/`. Never `Model.objects.get(pk=...)` from a URL param without scoping.
8. **Every investigation reaches a final status.** New failure paths must end in `finalize` with a `status_reason`.

## Conventions

### Python / Django
- Python 3.12, Django 5.2, DRF. Type-annotate everything; `mypy` must pass.
- ruff for lint and format (line length 100). No unused imports, no bare `except:`.
- Business logic lives in `services.py` / plain functions, not in views or serializers. Views are thin.
- Status changes go through the transition function in `apps/investigations/status.py`, which enforces the lifecycle in SPEC §7.1. Don't assign `investigation.status = ...` directly.
- Celery tasks are idempotent (safe to run twice), take IDs not model instances, and use `acks_late=True`.
- Migrations: one logical change per migration; never edit an applied migration.
- Settings come from env vars via `config/settings/`; no secrets in code or fixtures.

### LLM code (`agent/llm/`)
- Provider is **OpenAI** for now: official `openai` SDK, Responses API. Model comes from settings (`BUILDFIX_LLM_MODEL`, key `OPENAI_API_KEY`), never hard-coded in nodes. Nodes only import the `LLMClient` protocol, never `openai` directly.
- Structured output via `client.responses.parse(text_format=...)` with Pydantic schemas from `agent/schemas.py`. No function calling / tools.
- Set reasoning effort explicitly per node (SPEC §5.8).
- Always check the response before reading it: handle `status == "incomplete"` and refusals.
- Untrusted text (logs, file contents) goes inside delimited blocks in the user message, never in the system prompt.
- Record token usage on `AgentExecution` for every call.
- Prompt text lives in `agent/prompts/`. When changing a prompt, run `make eval` (with permission) and note before/after numbers in the PR.

### Frontend
- Next.js App Router, TypeScript strict, Tailwind + shadcn/ui, TanStack Query for server state.
- API types are generated from the OpenAPI schema (`make openapi`); don't hand-write response types.
- Same-site session cookie auth; send the CSRF header on unsafe requests. Never store tokens in localStorage.

## Testing

- Every backend change ships with tests. Use `factory_boy` factories in `tests/factories.py`.
- Unit tests must not hit the network: mock GitHub with `respx`, use `agent.llm.fake.FakeLLMClient`, and the fake sandbox executor.
- Security-relevant code (webhook signature, guards, redaction, tenancy, path handling, tarball extraction) needs explicit negative tests: tampered signatures, `../` paths, symlinks, skip markers, secrets in logs, cross-org access.
- Sandbox integration tests are marked `@pytest.mark.docker` and skipped when Docker isn't available.
- `make eval` uses real money and real model calls: don't run it without the user's go-ahead.

## Working in this repo

- **At the end of every phase, add an entry to [docs.md](docs.md)**: what was built, what changed from the plan/spec, and what is new (files, commands, settings, dependencies).
- Check PLAN.md for the current phase and don't build ahead of it unless asked. Tick off tasks in PLAN.md as they land.
- If a decision contradicts SPEC.md, update SPEC.md in the same change (and add a line to its "What changed" table if it's a deviation).
- Keep changes small and focused; don't add dependencies without saying why.
