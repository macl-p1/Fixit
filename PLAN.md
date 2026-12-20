# BuildFix AI — Build Plan

Companion to [SPEC.md](SPEC.md). One phase at a time: explain the plan, build it with tests, then add an entry to [docs.md](docs.md). Tick tasks as they land.

**Current phase:** Phase 2 — Agent (Phase 1 done 2026-12-20)

---

## Phase 0 — Project structure ✅
- [x] git repo, ignore/editor/env files, README
- [x] Django 5.2 backend with uv (Python 3.12), settings split by environment
- [x] Celery app with `agent` and `sandbox` queues
- [x] Docker Compose dev stack: postgres, redis, api, worker, sandbox-worker
- [x] Makefile, pre-commit, GitHub Actions CI
- [x] Health endpoint

## Phase 1 — Backend foundation ✅
- [x] PostgreSQL configuration (SQLite fallback for quick local tests)
- [x] Email-login custom User; register / login / logout / me / csrf with session auth, CSRF, login rate limit
- [x] Organization + OrganizationMember; personal org at signup; org-scoping helpers
- [x] Models: GitHubInstallation, Repository, Investigation, StatusChange, ProposedFix, PullRequest, AgentExecution
- [x] Status machine with persisted history, compare-and-set, 3-attempt limit
- [x] Read APIs: repositories, investigations (+ filters, detail, logs), pull requests, dashboard
- [x] Admin for all models
- [x] Tests: models, status machine, auth, API, tenant isolation, admin

## Phase 2 — Agent
- [ ] `apps/agent_service/`: `LLMClient` protocol + OpenAI adapter (structured outputs, token usage)
- [ ] Secret redaction for logs (`redact.py`) with a test corpus
- [ ] Log parsing: failed step, run command, error lines, stack-trace files, pytest node IDs
- [ ] Typed `AgentState` (SPEC §4.2) and Pydantic schemas for root cause + patch
- [ ] Read-only repo inspection tools (list, read, search) over a local workspace
- [ ] Nodes: `fetch_failure_logs`, `analyze_logs`, `retrieve_repository_context`, `identify_root_cause`, `generate_patch`
- [ ] Patch rules (paths, CI files, skip/xfail, size limits) and `git apply --check`
- [ ] LangGraph wiring with Postgres checkpointer; `AgentExecution` row per node; status transitions
- [ ] Celery task `agent.run_investigation(investigation_id)`
- [ ] Local fixture repos with seeded failures + `make eval` (real LLM — ask before running)

**Done when:** for the fixture repos, the agent produces a correct root cause and a patch that applies cleanly; low-confidence cases end as `unable_to_fix`.

## Phase 3 — Validation
- [ ] `apps/sandbox_service/`: runner image (Python 3.12, non-root, pytest)
- [ ] Workspace prep: safe extraction, dependency detection, cleanup
- [ ] Docker run with limits (CPU, memory, PIDs, disk, timeout), cap-drop, no-new-privileges, read-only root, network only for install, `--network=none` for tests
- [ ] `apply_patch`, `validate_patch`, `evaluate_validation`, `retry_patch` nodes; 3-attempt limit
- [ ] `POST /api/investigations/{id}/retry/`
- [ ] Stuck-investigation reaper (Celery beat)
- [ ] Docker-marked integration tests, including escape attempts

**Done when:** a fixture repo's failing test passes after the agent's patch in the sandbox, and a bad patch ends as `unable_to_fix` after 3 attempts with the output stored.

## Phase 4 — GitHub integration
- [ ] GitHub App (permissions per SPEC §3.2) and setup docs
- [ ] App JWT + short-lived installation tokens; host-allowlisted HTTP client
- [ ] `GET /api/github/install/`, `GET /api/github/callback/` (verify the user can access the installation)
- [ ] Repository listing, `POST /api/repositories/connect/`, `DELETE /api/repositories/{id}/`
- [ ] `POST /api/webhooks/github/`: HMAC check, idempotency by delivery ID, loop/fork guards, fast 202
- [ ] Real log retrieval and repo download for the agent
- [ ] `create_pull_request` + `finalize_investigation` nodes (branch, commit, push, PR body)

**Done when:** pushing a broken commit to a test repo produces one investigation and an open PR with the fix.

## Phase 5 — Frontend
- [ ] Next.js + TypeScript + Tailwind; types generated from OpenAPI; CSRF-aware fetch
- [ ] Register / login; dashboard; repository page; investigation detail (logs, analysis, patch diff, validation output, PR link) with polling; settings
- [ ] `frontend` service in Docker Compose

## Phase 6 — Deployment (AWS)
- [ ] Production Docker Compose (gunicorn, Next.js, Caddy for HTTPS)
- [ ] EC2 instance with IAM role; RDS PostgreSQL if budget allows; S3 bucket for logs/artifacts; ECR repositories; CloudWatch logs + basic alarms; secrets in SSM Parameter Store
- [ ] Deploy script / docs in README

## Phase 7 — Hardening
- [ ] Sandbox review (consider a dedicated host + gVisor), rate limits on webhook, failure handling review
- [ ] Demo repository with seeded failures
- [ ] Documentation pass

---

## Decisions log

| Date | Decision |
|---|---|
| 2026-12-20 | LLM provider: OpenAI (`openai` SDK) behind `LLMClient`; model from `BUILDFIX_LLM_MODEL` |
| 2026-12-20 | Lean MVP (SPEC v2): single EC2 + Docker Compose; no ECS/ALB/NAT/ElastiCache/X-Ray |
| 2026-12-20 | Session-cookie auth with CSRF; same-site frontend |
| 2026-12-20 | One investigation per workflow run (unique repository + run ID) |
| 2026-12-20 | Status changes only through `transition()`, each recorded as a `StatusChange` |
| 2026-12-20 | Model gets read-only repo inspection tools only; code performs every action |

## Open questions
- Which OpenAI model to use (default placeholder `gpt-5`).
- Domain name and GitHub App name (Phase 4).
- RDS from day one, or Postgres in Compose first (Phase 6)?
