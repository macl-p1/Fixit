# BuildFix AI

Investigates failed GitHub Actions runs on Python repositories, finds the root cause, generates a patch, validates it in an isolated Docker sandbox, and opens a pull request for human review. It never merges.

- Spec: [SPEC.md](SPEC.md) · Build plan: [PLAN.md](PLAN.md) · Per-phase log: [docs.md](docs.md) · Agent instructions: [CLAUDE.md](CLAUDE.md)
- Status: Phases 0–3 built (structure, backend, agent, sandbox validation). Next: GitHub integration and PRs.

## Architecture (MVP)

Django + DRF API, a Celery worker (agent queue), sandbox-runner (pulls sandbox jobs from an internal API), Redis, PostgreSQL, LangGraph agent using OpenAI, Docker sandbox for running tests, Next.js frontend. In production everything runs with Docker Compose on one EC2 instance, plus S3, ECR, CloudWatch and optionally RDS (SPEC §8).

## Local development

Requirements: Docker with Compose, [uv](https://docs.astral.sh/uv/), make.

```bash
make env                  # .env from .env.example + generated local passwords and keys
                          # then set OPENAI_API_KEY and GITHUB_ALLOWED_ACCOUNTS=<your GitHub login>
make sandbox-image        # the sandbox runner image and the sandbox egress proxy image
make up                   # postgres, redis, api, worker, beat, sandbox-proxy, sandbox-runner, frontend;
                          # also creates the dev runner key in .runner.env (git-ignored, 0600)
make migrate              # migrations
make superuser            # optional: Django admin at http://localhost:8000/admin/
docker compose -f infra/docker-compose.yml --env-file .env exec api \
  python manage.py create_invite you@example.com   # registration is invite-only by default
curl localhost:8000/api/health/
# Web UI: http://localhost:3000 (Next.js; proxies /api/* to Django, so one origin)
```

Postgres and Redis aren't published on the host, and the API and UI listen on 127.0.0.1 only. Sandbox containers install dependencies on an internal network whose only exit is `sandbox-proxy` (HTTPS to PyPI only). Pause all new investigations and retries with `manage.py intake pause --reason "..."` (`intake resume` to undo).

Backend checks without Docker:

```bash
cd backend
uv sync
uv run pytest             # SQLite in memory; set DATABASE_URL to use Postgres
```

`make help` lists all commands.

## Frontend (Phase 5)

Next.js (App Router, TypeScript, Tailwind) in `frontend/`, built one-to-one from the Claude Design
wireframes (`frontend/src/app/design.css` holds the design system's tokens and classes, copied as-is).
Node isn't needed on the host: everything runs in the `node:22-alpine` container.

```bash
make fe-install   # npm ci (install scripts disabled)
make fe-types     # regenerate src/lib/api/schema.ts after `make openapi`
make fe-lint      # ESLint + tsc
make fe-test      # Vitest
make fe-build     # production build
```

The UI talks to Django through a same-origin proxy (`/api/*`), with the session cookie and
`X-CSRFToken`; it polls (3 s on a running investigation, 10 s on lists) instead of WebSockets.

## API (Phase 1)

Base path `/api/`, session cookie + CSRF. Get the cookie from `GET /api/auth/csrf/`, then send `X-CSRFToken` on POST/PATCH.

| Endpoint | |
|---|---|
| `POST /api/auth/register/`, `/login/`, `/logout/`; `GET/PATCH /api/auth/me/` | auth |
| `GET /api/github/install/`, `GET /api/github/callback/` | install the GitHub App (owners/admins) |
| `GET /api/github/installations/`, `/{id}/repositories/` | installations and the repos they can see |
| `GET /api/repositories/`, `/{id}/`; `POST /api/repositories/connect/`; `DELETE /api/repositories/{id}/` | connected repos |
| `POST /api/webhooks/github/` | GitHub webhooks (HMAC-signed) |
| `POST /api/investigations/{id}/retry/` | retry a failed investigation |
| `GET /api/investigations/?repository=&status=`, `/{id}/`, `/{id}/logs/` | investigations |
| `GET /api/pull-requests/`, `/{id}/` | generated PRs |
| `GET /api/dashboard/` | dashboard numbers |

OpenAPI schema: `GET /api/schema/`, or `make openapi` to write `backend/openapi.yaml`.

## Running the agent

1. Create a GitHub App with the permissions, events, callback URL and webhook URL listed in `.env.example`, and put its ID, slug, private key, webhook secret and OAuth client ID/secret in `.env`.
2. Set `OPENAI_API_KEY` and `BUILDFIX_LLM_MODEL` in `.env`, then `make up`.
3. Push `examples/demo-repo` to a new GitHub repo; its CI fails on purpose (see its README).
4. Either let the webhook start it (GitHub must be able to reach `/api/webhooks/github/`; locally, create a channel at https://smee.io/new, set it as the App's webhook URL and as `SMEE_URL` in `.env`, and keep `make smee` running), or run `make investigate REPO=<you>/buildfix-demo RUN=<run-id> ORG=<org-id>`. Follow `/api/investigations/<id>/`.

To connect a repository through the API: open `/api/github/install/` while signed in, install the App on the repo, then `POST /api/repositories/connect/` with the installation and repository IDs from `/api/github/installations/{id}/repositories/`.

Each patch is checked in a throwaway Docker container: first the failing check without the patch (it must still fail), then with the patch (it must pass). A validated fix becomes a pull request on a new `buildfix/<id>-<sha>` branch against the branch that failed, and the investigation ends `completed`. BuildFix never merges. `POST /api/investigations/{id}/retry/` restarts a `failed` / `unable_to_fix` investigation.

**Sandbox caveat:** the containers are locked down (non-root, read-only root, no capabilities, resource limits, no network while tests run, no credentials), but Docker alone is not a complete security boundary, and `sandbox-runner` holds the Docker socket, which is root-equivalent on the host (it holds no app secrets, only its runner key). Use BuildFix only on repositories you trust until the runner moves to its dedicated gVisor host (Phase 6.3 S7–S9). `make eval` measures it on the seeded fixtures in `evals/` (dry run unless `ARGS="--yes"`).

## Deployment

Not deployed yet. Phase 6 (planned in [PLAN.md](PLAN.md), see SPEC §8) runs BuildFix on AWS:
- an ALB with ACM and WAF in front of an app host (Docker Compose: API, web, agent worker);
- a **separate sandbox host** that runs repository code under gVisor and holds no application secrets;
- RDS PostgreSQL and ElastiCache;
- Secrets Manager, ECR, CloudWatch alarms, GuardDuty, AWS Backup and budgets;
- deploys from GitHub Actions through OIDC, with automatic rollback.

It ships in two stages: owner-only production first, then a small invited private beta after a security gate.
