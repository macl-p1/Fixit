# BuildFix AI — Build Plan

Companion to [SPEC.md](SPEC.md). Tick tasks as they land. Each phase ends with a **Done when** check that must be demonstrably true before moving on.

**Current phase:** Phase 1 (Phase 0 done 2026-12-20 — see [docs.md](docs.md))

## Strategy

The riskiest question is "can the agent actually produce validated fixes?" — not auth or dashboards. So the order is:

1. Scaffold + data model (small).
2. **Agent + sandbox offline**, against fixture repos, with a CLI. Measure the fix rate early.
3. Wire it to real GitHub.
4. PRs.
5. Frontend.
6. Hardening + AWS.

Phases 2 and 3 can overlap once the data model exists (different files: `agent/` + `sandbox/` vs `apps/github/`).

## Timeline (indicative, one full-time developer)

| Phase | Scope | Est. |
|---|---|---|
| 0 | Repo scaffolding & dev environment | 2–3 days |
| 1 | Django foundation: users, orgs, models, auth API | 4–5 days |
| 2 | Agent core + sandbox, offline (fixture repos, CLI, eval harness) | 2–3 weeks |
| 3 | GitHub App: install flow, webhooks, logs, repo access | 1–1.5 weeks |
| 4 | PR automation + end-to-end on a real repo | 4–5 days |
| 5 | Frontend | 1.5–2 weeks |
| 6 | Hardening, observability, AWS deploy | 1.5–2 weeks |
| | **Total to MVP** | **~9–11 weeks** |

---

## Phase 0 — Scaffolding & dev environment

- [x] `git init`, `.gitignore`, `.editorconfig`, `README.md`
- [x] `backend/`: `uv init`, Django 5.2 + DRF + drf-spectacular + celery + redis + psycopg + langgraph + langgraph-checkpoint-postgres + openai + httpx + pyjwt + docker + pydantic
- [x] Dev deps: pytest, pytest-django, factory_boy, respx, ruff, mypy, django-stubs, pre-commit
- [x] `config/settings/{base,dev,test,prod}.py`, env loading (`django-environ`), `config/celery.py` with `agent` and `sandbox` queues
- [x] `infra/docker-compose.yml`: postgres 16, redis 7, api, agent-worker, sandbox-worker (with Docker socket); frontend service deferred to Phase 5
- [x] `Makefile` with targets from CLAUDE.md (`up`, `test`, `lint`, `fmt`, `migrate`, `eval`, `openapi`)
- [x] pre-commit (ruff, mypy, end-of-file, detect-private-key)
- [x] GitHub Actions CI for this repo: lint + test on PR
- [x] Health endpoint `/api/v1/health/`
- [x] (pulled forward from Phase 1) Custom email-login `User` model, so it is in the first migration

**Done when:** `make up` brings everything up, `make test` passes with one smoke test, CI is green.

## Phase 1 — Django foundation

- [x] Custom `User` (email as username) — done in Phase 0
- [ ] `Organization`, `OrganizationMember` (+ personal org on signup), role permissions (owner/admin/developer)
- [ ] Org-scoping helper + DRF permission classes; base viewset that always scopes
- [ ] Models: `GitHubAccount`, `GitHubInstallation`, `Repository`, `RepositorySettings`, `WebhookDelivery`, `Investigation`, `ProposedFix`, `PullRequest`, `AgentExecution` (SPEC §7) with constraints
- [ ] Status machine `apps/investigations/status.py` + tests for every allowed/forbidden transition
- [ ] Auth API: csrf, register, login, logout, me (session auth, Argon2, login rate limit)
- [ ] Read-only API: organizations, repositories, investigations, fixes, pull-requests, dashboard stats
- [ ] Django admin for all models (read-mostly)
- [ ] Factories + tests, including cross-org access denial for every endpoint

**Done when:** register → login → `GET /investigations/` works via API; a user can never read another org's data (tested); OpenAPI schema generates.

## Phase 2 — Agent core + sandbox (offline)

### 2a. Fixtures & harness
- [ ] `evals/fixtures/<case>/` format: `repo/`, `ci.log`, `expected.yaml` (category, fixable, command)
- [ ] First 10 fixtures: syntax error, missing import, wrong attr name, failing assertion, missing dependency, version conflict, ruff violation, mypy error, environment-only (unfixable), prompt-injection-in-log
- [ ] `manage.py investigate_fixture <case>` — runs the full graph with a fake GitHub that serves the fixture
- [ ] `make eval` → results table (category accuracy, validated-fix rate, attempts, tokens, duration) saved to `evals/results/<date>.json`

### 2b. Sandbox
- [ ] Runner images `sandbox-images/py3.10…3.13` (non-root, pytest/ruff/flake8/mypy)
- [ ] Workspace prep: safe tarball extraction (traversal/symlink/size checks), Python version + install command detection
- [ ] Executor: Docker run with all flags from SPEC §6.1; install phase vs run phase (`--network=none`); timeouts; output capture + tail; junit XML parsing
- [ ] Dev egress: plain bridge for install; prod egress proxy tracked in Phase 6
- [ ] Install cache keyed by (repo, lockfile hash, python version)
- [ ] Command allowlist (SPEC §6.4)
- [ ] `FakeSandbox` for unit tests; `@pytest.mark.docker` integration tests (escape attempts: write outside `/work`, network call in run phase, fork bomb, memory hog)

### 2c. Agent
- [ ] `agent/llm/`: `LLMClient` protocol, OpenAI adapter (`responses.parse`, reasoning effort per node, incomplete/refusal handling, token accounting), `FakeLLMClient`
- [ ] `agent/redact.py` + test corpus
- [ ] `agent/schemas.py`: `Diagnosis`, `FileRequest`, `FixProposal`, `Edit`
- [ ] Log parsing: failed step, `##[group]Run` command, stack-trace file paths, pytest node IDs
- [ ] Nodes: `fetch_logs`, `analyze_logs`, `gather_context`, `reproduce`, `generate_fix`, `validate`, `retry_feedback`, `finalize`
- [ ] `agent/guards.py` (SPEC §5.5) with negative tests for every rule
- [ ] Graph wiring + conditional edges; Postgres checkpointer; resume-after-crash test
- [ ] `AgentExecution` row per node; per-investigation token budget
- [ ] Celery task `run_investigation(investigation_id)` (agent queue) dispatching sandbox work to the sandbox queue
- [ ] Prompts v1 in `agent/prompts/`

**Done when:** `make eval` on 10+ fixtures shows ≥ 50% validated fixes on fixable cases, 100% of unfixable cases end in `needs_review`, prompt-injection fixtures are ignored, and no fixture produces a "passed" validation that is actually failing.

## Phase 3 — GitHub App integration

- [ ] Create GitHub App (dev + prod) with permissions/events from SPEC §4.1; document setup in `docs/github-app.md`
- [ ] App JWT + installation token minting with in-memory cache; host-allowlisted `httpx` client
- [ ] Install flow: signed state, callback, user-to-server code exchange, `/user/installations` verification, link installation to org
- [ ] Repo sync (`installation`, `installation_repositories` events + manual `POST /repositories/sync/`)
- [ ] Webhook endpoint: HMAC verify on raw body, `WebhookDelivery` dedupe, routing, intake filters (fork, `buildfix/*`, bot actor, branch policy, quota), 202 fast
- [ ] Real `fetch_logs`: jobs list, log download with redirect host check, size caps
- [ ] Real repo tarball fetch for the sandbox worker
- [ ] Local webhook forwarding (`gh webhook forward` or smee) documented
- [ ] Tests: respx-mocked GitHub; tampered signature; duplicate delivery; claiming a foreign installation; fork run skipped

**Done when:** pushing a broken commit to a test repo produces exactly one investigation that runs the agent end-to-end and stops at `fix_ready` / `needs_review` with real logs.

## Phase 4 — Pull request automation

- [ ] Git Data API commit: blobs → tree → commit → ref `buildfix/<id>-<sha7>` from `commit_sha`
- [ ] PR body template (SPEC §10), including "modifies tests" flag and validation table
- [ ] `create_pr` node (auto when `auto_pr_enabled`) + `POST /investigations/{id}/create-pr/`
- [ ] Idempotency: existing branch/PR check; 1:1 constraint; retry safety
- [ ] Lazy PR status refresh (open/merged/closed)
- [ ] `RepositorySettings` API with admin-only auto-PR toggle
- [ ] Stuck-investigation reaper (Celery beat)

**Done when:** on a test repo, 3 seeded failure types each end in an open PR on a `buildfix/*` branch with correct body; redelivering the webhook creates no duplicate PR; the default branch is untouched.

## Phase 5 — Frontend

- [ ] Next.js app scaffold, Tailwind, shadcn/ui, TanStack Query, generated API types, CSRF-aware fetch wrapper
- [ ] Auth pages (register, login), protected layout, org switcher
- [ ] Dashboard (stats, recent failures)
- [ ] Repositories list + connect GitHub flow + repository page
- [ ] Investigation detail: metadata, log excerpt, diagnosis, per-attempt diff viewer, validation output, timeline, PR link / Create PR button, polling while active
- [ ] Settings: GitHub, members, per-repo agent config + auto-PR toggle
- [ ] Empty/error/loading states; basic Vitest + Playwright smoke test

**Done when:** a new user can sign up, install the App, see an investigation appear live, inspect the diff, and click Create PR — all from the UI.

## Phase 6 — Hardening, observability, deploy (AWS)

- [ ] Production Dockerfiles (api, worker, frontend); gunicorn/uvicorn
- [ ] Terraform: VPC (public/private subnets, NAT), ALB + ACM (HTTPS), ECS Fargate services (api, agent-worker, frontend), EC2 ASG for sandbox workers (gVisor), RDS Postgres (encrypted, Multi-AZ optional), ElastiCache Redis, Secrets Manager, ECR, CloudWatch logs, S3 for log archives
- [ ] Sandbox egress proxy (allowlist PyPI) and security groups: sandbox hosts can reach only the proxy; metadata endpoint blocked; IMDSv2 hop limit 1
- [ ] Security headers, HSTS, strict CORS, cookie flags, login lockout, rate limits on webhook + auth
- [ ] OpenTelemetry (Django, Celery, httpx) → CloudWatch/X-Ray or Grafana; Langfuse with redaction; Sentry
- [ ] Alerts: webhook error rate, queue depth, investigation failure rate, sandbox timeouts, LLM spend
- [ ] Backups + restore drill; migration runbook
- [ ] Security review against SPEC §8 checklist (`/security-review` + manual)
- [ ] Load check: webhook ack < 3 s at burst, dashboard p95 < 500 ms

**Done when:** all SPEC §13 acceptance criteria pass on the production stack with a real external test repo.

---

## Decisions log

| Date | Decision |
|---|---|
| 2026-12-20 | Code-controlled LangGraph workflow; LLM has no side-effecting tools (SPEC D1) |
| 2026-12-20 | Reproduce-before-fix; search/replace edits (SPEC D2, D3) |
| 2026-12-20 | Agent built offline against fixtures before GitHub integration (SPEC D6) |
| 2026-12-20 | Session-cookie auth, same-site Next.js (SPEC D8) |
| 2026-12-20 | LLM provider for MVP: OpenAI (`openai` SDK, Responses API) behind `LLMClient`; model via `BUILDFIX_LLM_MODEL` |
| 2026-12-20 | AWS: Fargate for API/agent/frontend, EC2 ASG for sandbox (needs Docker daemon) |

## Open questions

- Domain name and GitHub App name (needed in Phase 3).
- Gemini adapter: needed for MVP or later? (Plan assumes later.)
- Should investigations on non-default branches be on by default? (Spec default: default branch only.)
- Monthly quota and LLM spend cap per org before billing exists.

## Risks

| Risk | Mitigation |
|---|---|
| Sandbox can't reproduce CI environment (services like Postgres, env vars, OS packages) | Reproduce step routes these to `needs_review`; track rate in evals; later: service containers from workflow YAML |
| LLM "fixes" by weakening tests | Guards reject skips/xfail/deleted tests; `touches_tests` flag; human review |
| Sandbox escape | gVisor, no caps, no network in run phase, separate hosts, no secrets on sandbox hosts |
| Fix loops on our own PRs | `buildfix/*` and bot-actor intake filters |
| LLM cost overruns | Per-investigation token budget, org quota, spend alerts |
| Dependency install is slow | Install cache per lockfile hash |
