# BuildFix AI

[![CI](https://github.com/macl-p1/Fixit/actions/workflows/ci.yml/badge.svg)](https://github.com/macl-p1/Fixit/actions/workflows/ci.yml)

BuildFix AI investigates failed GitHub Actions runs on Python repositories. It finds the root cause, writes a patch, proves the patch in an isolated sandbox, and opens a pull request for a human to review. **It never merges and never pushes to an existing branch.**

- Spec: [SPEC.md](SPEC.md) · Plan: [PLAN.md](PLAN.md) · Change log per phase: [docs.md](docs.md) · Contributor/agent rules: [CLAUDE.md](CLAUDE.md)
- Security audits: [audit_1.md](audit_1.md), [audit_2.md](audit_2.md) · Field test on real projects: [field-test/scorecard.md](field-test/scorecard.md)

## Status

The product runs end to end locally (phases 0–5 and the sandbox-runner split of phase 6.3). It has been field-tested on forks of real open-source projects (python-slugify, itsdangerous) across logic bugs, renames, lint and type errors, dependency upgrades, flaky tests, subfolder layouts and hostile test code. **Not deployed yet:** AWS production (phase 6) is planned but hasn't been started. Until the sandbox runs on its dedicated gVisor host, use BuildFix only on repositories you trust.

## How it works

```mermaid
flowchart LR
    GH[GitHub Actions<br/>run fails] -->|workflow_run webhook<br/>or 5-min poll| API[Django API<br/>intake gate]
    API --> Q[(Redis<br/>Celery queue)]
    Q --> W[Agent worker<br/>LangGraph]
    W -->|logs, code| GHAPI[GitHub App API]
    W <-->|read-only tools| LLM[LLM<br/>OpenAI · OpenRouter · NVIDIA]
    W -->|job + workspace archive| JOBS[Internal job API]
    JOBS --> R[sandbox-runner]
    R --> S[Throwaway container<br/>gVisor, offline tests]
    S -->|redacted results| JOBS
    W -->|validated fix| PR[Pull request<br/>buildfix/id-sha]
    API --- DB[(PostgreSQL)]
    UI[Next.js dashboard] --> API
```

1. **Intake.** A failed run reaches the API by webhook (or by polling for missed runs). The intake gate checks the pause switch, the account allowlist, one active investigation per repository, and a daily per-organization cap. A run refused only because of the cap waits on the dashboard and starts on its own once there's room.
2. **Reproduce first.** The worker downloads the logs and the code. In the sandbox it runs the failing check exactly as CI did: the same command, the step's working directory and the workflow's plain `env:`. Runs that can't be fixed stop here, before any model call: the check passes, dependencies can't install, a test dependency is missing, the step isn't a Python check, or no test can run.
3. **Diagnose and patch.** The model gets redacted logs, the sandbox output and read-only tools: list, read and search the workspace. It never writes files, runs commands or calls GitHub. It returns a root cause and a patch.
4. **Patch rules.** Paths must stay inside the repo, regular files only. The patch can't skip or xfail tests, change test selection or touch pytest internals. Fixes that only edit tests aren't accepted, and neither are workflow edits unless enabled. Then `git apply --check`.
5. **Validate.** The patched code and a pristine baseline run in fresh containers. Validation is a **test-failure diff**: the claimed failing tests must fail in the baseline and pass after the patch. No test may disappear or newly fail. A new failure is re-run on its own to rule out flakiness. A control test built into the sandbox image must come out `xfailed`, which proves the run wasn't tampered with.
6. **Pull request.** Only a `passed` or `passed_with_preexisting_failures` verdict opens a PR, on a new `buildfix/<id>-<sha>` branch. A run gets up to 3 attempts, and each new attempt sees the errors of every earlier one. Every investigation ends `completed`, `failed` or `unable_to_fix`.

## Safety model

| Concern | What BuildFix does |
|---|---|
| Repository code | Runs only in the sandbox: a fresh container per run, uid 10001, read-only root, `cap_drop=ALL`, no-new-privileges, CPU/memory/PID limits, size-capped tmpfs, empty environment, no host mounts. Dependencies install through a PyPI-only egress proxy; the network is removed and proven gone before tests run. gVisor (`runsc`) is supported and tested. |
| Docker socket | Only `sandbox-runner` mounts it. The runner holds no app secrets (only its runner key) and has no database access. It pulls jobs from a lease-checked internal API and posts strictly validated, re-redacted results. |
| Secrets | GitHub App keys, installation tokens and LLM keys never reach prompts, logs, agent state or containers. User-supplied API keys are stored only as AES-256-GCM ciphertext and never returned by any API. A failing user key fails the run; BuildFix never falls back to another key. |
| Logs and output | Redacted before they reach the model, the database or app logs. |
| Tenants | Every API query is scoped to the user's organizations. |
| GitHub | Installation tokens are scoped to one repository and the needed permissions. Registration is invite-only, with an allowlist of GitHub accounts BuildFix may act for. |

Hostile test code was tried in the field test (S14). Network, metadata, process, disk and token-leak probes were all contained: [scorecard](field-test/scorecard.md).

## Tech stack

Django 5.2 + DRF · Celery + Redis · PostgreSQL 16 · LangGraph · OpenAI SDK (OpenAI, OpenRouter, NVIDIA) · Docker + gVisor · Next.js (App Router, TypeScript, Tailwind) · uv, ruff, mypy `--strict`, pytest, Vitest.

## Repository layout

```
backend/            Django project (Python 3.12, uv)
  apps/
    accounts/           email login, auth API
    organizations/      organizations, members, scoping
    github_integration/ GitHub App client, install flow, webhooks
    repositories/       connected repositories
    investigations/     investigations, status machine, intake gate, dashboard
    agent_service/      LangGraph agent: nodes, prompts, LLM clients, patch rules, validation policy
    sandbox_service/    sandbox executor, install/check commands, job API, JUnit parsing, CI env
    pull_requests/      PRs opened from validated fixes
    llm_keys/           bring-your-own API keys (encrypted)
  sandbox_runner/     standalone runner for the sandbox host (no DB, no app secrets)
  tests/              pytest suite
frontend/           Next.js dashboard
sandbox-images/     sandbox image (python3.12) and PyPI-only egress proxy
infra/              Docker Compose (dev, prod app host, sandbox host), host bootstrap, AWS templates
evals/              seeded-failure fixtures for `make eval`
examples/           demo repository that fails on purpose
field-test/         field-test scorecard
```

## Run it locally

Requirements: Docker with Compose, [uv](https://docs.astral.sh/uv/), make. Node isn't needed on the host.

```bash
make env            # .env from .env.example with generated local passwords and keys
make sandbox-image  # sandbox image and egress proxy image
make up             # postgres, redis, api, worker, beat, sandbox-proxy, sandbox-runner, frontend
make migrate
```

In `.env`, set `GITHUB_ALLOWED_ACCOUNTS` to your GitHub login. Set `OPENAI_API_KEY` too, or add a key later in the web UI.

- Web UI: http://localhost:3000 · API health: http://localhost:8000/api/health/
- Registration is invite-only:

  ```bash
  docker compose -f infra/docker-compose.yml --env-file .env exec api python manage.py create_invite you@example.com
  ```
- `make up-gvisor` runs the sandbox containers under gVisor; it requires `runsc` to be registered with Docker.
- `make down` stops everything. `make help` lists all commands.

Postgres and Redis aren't published on the host; the API and UI listen on 127.0.0.1 only. To pause all new investigations and retries: `manage.py intake pause --reason "..."` (`intake resume` undoes it).

### Connect GitHub

1. Create a GitHub App with the permissions, events, callback URL and webhook URL listed in `.env.example`. Put its ID, slug, private key, webhook secret and OAuth client ID/secret in `.env`.
2. For webhooks on a local machine: create a channel at https://smee.io/new. Set it as the App's webhook URL and as `SMEE_URL` in `.env`, then keep `make smee` running.
3. In the web UI, install the App on a repository and connect it. The next failed run starts an investigation, or start one by hand:

   ```bash
   make investigate REPO=<owner>/<repo> RUN=<run-id> ORG=<org-id>
   ```

`examples/demo-repo` is a small repository whose CI fails on purpose; push it to try the whole flow.

### Model providers

The key used for a run is picked per run, in this order: the user's own key, then the organization's key, then `OPENAI_API_KEY`. In **Settings**, a user or organization can add a key for:
- **OpenAI** (Responses API);
- **OpenRouter** (OpenAI-compatible; it waits out rate limits);
- **NVIDIA** hosted models (Chat Completions).

`BUILDFIX_LLM_MODEL` sets the default model. `BUILDFIX_LLM_STRONG_MODEL` optionally sets a stronger one for root cause and patch.

## API

Base path `/api/`; session cookie plus CSRF. Get the cookie from `GET /api/auth/csrf/`, then send `X-CSRFToken` on unsafe requests. Full schema at `GET /api/schema/`, or run `make openapi`.

| Endpoint | Purpose |
|---|---|
| `POST /api/auth/register/`, `/login/`, `/logout/`; `GET/PATCH /api/auth/me/` | auth |
| `GET /api/github/install/`, `/callback/`, `/installations/`, `/installations/{id}/repositories/` | GitHub App install and visible repos |
| `GET /api/repositories/`, `/{id}/`; `POST /api/repositories/connect/`; `DELETE /api/repositories/{id}/` | connected repositories |
| `POST /api/webhooks/github/` | GitHub webhooks (HMAC-signed) |
| `GET /api/investigations/?repository=&status=`, `/{id}/`, `/{id}/logs/`; `POST /{id}/retry/` | investigations (retry: owners/admins) |
| `GET /api/pull-requests/`, `/{id}/` | generated PRs |
| `GET/POST /api/llm-keys/`, `DELETE /{id}/`, `POST /{id}/check/` | bring-your-own model keys |
| `GET /api/dashboard/` | dashboard numbers and runs waiting for the daily limit |

## Tests and checks

```bash
make test               # backend pytest (SQLite in memory; set DATABASE_URL for Postgres)
make lint               # ruff + format check + mypy --strict
make test-docker        # real-container containment tests (needs the sandbox image)
make test-docker-runsc  # the same tests under gVisor
make fe-lint fe-test    # frontend ESLint + tsc, Vitest
make eval               # agent on seeded fixtures (dry run unless ARGS="--yes")
```

Security-relevant code ships with negative tests: tampered signatures, `../` paths, symlinks, skip markers, secrets in logs, cross-organization access, sandbox escapes.

## Deployment (planned)

Phase 6 in [PLAN.md](PLAN.md) puts BuildFix on AWS:
- an ALB (with ACM and WAF) in front of an app host running Docker Compose with the API, web and agent worker;
- a **separate sandbox host** that runs repository code under gVisor, sits behind a host firewall and holds no application secrets;
- RDS, ElastiCache, Secrets Manager, ECR and CloudWatch;
- deploys from GitHub Actions through OIDC, with rollback.

It ships in two stages: owner-only production first, then a small invited beta after a security gate.
