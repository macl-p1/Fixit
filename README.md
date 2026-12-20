# BuildFix AI

Investigates failed GitHub Actions runs on Python repositories, finds the root cause, generates a patch, validates it in an isolated Docker sandbox, and opens a pull request for human review. It never merges.

- Spec: [SPEC.md](SPEC.md) · Build plan: [PLAN.md](PLAN.md) · Per-phase log: [docs.md](docs.md) · Agent instructions: [CLAUDE.md](CLAUDE.md)
- Status: Phases 0–2 done (structure, backend, agent). Next: sandbox validation.

## Architecture (MVP)

Django + DRF API, Celery workers (agent and sandbox queues), Redis, PostgreSQL, LangGraph agent using OpenAI, Docker sandbox for running tests, Next.js frontend. In production everything runs with Docker Compose on one EC2 instance, plus S3, ECR, CloudWatch and optionally RDS (SPEC §8).

## Local development

Requirements: Docker with Compose, [uv](https://docs.astral.sh/uv/), make.

```bash
cp .env.example .env      # set OPENAI_API_KEY when you reach Phase 2
make up                   # postgres, redis, api, worker, sandbox-worker
make migrate
make superuser            # optional: Django admin at http://localhost:8000/admin/
curl localhost:8000/api/health/
```

Backend checks without Docker:

```bash
cd backend
uv sync
uv run pytest             # SQLite in memory; set DATABASE_URL to use Postgres
```

`make help` lists all commands.

## API (Phase 1)

Base path `/api/`, session cookie + CSRF. Get the cookie from `GET /api/auth/csrf/`, then send `X-CSRFToken` on POST/PATCH.

| Endpoint | |
|---|---|
| `POST /api/auth/register/`, `/login/`, `/logout/`; `GET/PATCH /api/auth/me/` | auth |
| `GET /api/repositories/`, `/api/repositories/{id}/` | connected repos |
| `GET /api/investigations/?repository=&status=`, `/{id}/`, `/{id}/logs/` | investigations |
| `GET /api/pull-requests/`, `/{id}/` | generated PRs |
| `GET /api/dashboard/` | dashboard numbers |

OpenAPI schema: `GET /api/schema/`, or `make openapi` to write `backend/openapi.yaml`.

## Running the agent (Phase 2)

1. Create a GitHub App (read-only for now: Actions, Contents, Metadata), install it on a test repo, and set `GITHUB_APP_ID` plus `GITHUB_APP_PRIVATE_KEY_PATH` (or `GITHUB_APP_PRIVATE_KEY`) in `.env`.
2. Set `OPENAI_API_KEY` and `BUILDFIX_LLM_MODEL` in `.env`, then `make up`.
3. Push `examples/demo-repo` to a new GitHub repo; its CI fails on purpose (see its README).
4. `make investigate REPO=<you>/buildfix-demo RUN=<run-id> ORG=<org-id>` and follow `/api/investigations/<id>/`.

The agent stops at status `validating` ("patch ready") until the Phase 3 sandbox exists. `make eval` measures it on the seeded fixtures in `evals/` (dry run unless `ARGS="--yes"`).

## Deployment

AWS EC2 + Docker Compose: added in Phase 6.
