# BuildFix AI — MVP Specification

**Version:** 2.0 (lean MVP) · **Last updated:** 2026-12-20

BuildFix AI investigates and fixes failed GitHub Actions runs for Python repositories. It reads the failure logs, finds the root cause, generates a patch, validates it in an isolated Docker sandbox, and opens a pull request for a human to review. It never merges.

**Product principle:** build a working product first. Avoid premature infrastructure.

**Core objective:** autonomously fix real Python repository failures and propose validated fixes through GitHub PRs.

---

## 1. Core workflow

1. A developer connects a GitHub repository (GitHub App install).
2. A GitHub Actions workflow fails; GitHub sends a webhook.
3. Django verifies the signature, creates an investigation (once per workflow run) and queues it.
4. A Celery worker runs the LangGraph agent.
5. The agent fetches the failure logs and relevant source files and identifies the root cause.
6. The agent generates a unified-diff patch and applies it in a temporary workspace.
7. Tests run inside an isolated Docker sandbox.
8. If validation passes, BuildFix creates a branch, commits, pushes and opens a PR.
9. The developer reviews and merges manually. The dashboard shows the result.

Human approval is mandatory before any merge.

## 2. Technology stack

| Area | Choice |
|---|---|
| Backend | Python 3.12, Django 5.2, Django REST Framework, PostgreSQL 16, Celery 5, Redis 7 |
| Agent | LangGraph; **OpenAI** via the official `openai` SDK for now (owner's choice; the spec allows Claude or Gemini later); structured outputs; read-only tool-based repository inspection |
| Frontend | Next.js, TypeScript, Tailwind CSS, React |
| Code execution | Docker, temporary workspaces, pytest |
| GitHub | GitHub App, REST API, Actions webhooks, Pull Request API |
| Deployment | AWS EC2 + Docker Compose, RDS PostgreSQL (optional at first), S3, ECR, IAM, CloudWatch |
| Tooling | uv, ruff, mypy (strict), pytest, factory_boy |

The LLM is behind a small `LLMClient` interface so another provider can be added later without touching the agent nodes.

## 3. MVP scope

### 3.1 Authentication
Register, log in, log out, current user, per-user dashboard. Django's built-in auth with an email-login custom user and session cookies + CSRF. No custom auth system.

### 3.2 GitHub integration
GitHub App install flow, repository listing, repository connection, webhook endpoint with signature verification, failed-workflow detection, run metadata and failure log retrieval. Python repositories only.

App permissions (least privilege): Actions read, Contents read/write, Pull requests read/write, Metadata read. Events: `workflow_run`, `installation`, `installation_repositories`.

**Install flow (Phase 4):** `/api/github/install/` redirects to GitHub with a signed, single-use, session-bound `state`. On the callback, the `code` is exchanged for a one-time user token, and `GET /user/installations` must list the installation, so nobody can claim an installation they can't access. The App's "Request user authorization (OAuth) during installation" setting must be on. Only owners and admins install, connect or disconnect. Disconnecting is soft (`is_active = false`), so history is kept.

**Webhooks (Phase 4):** the signature is checked on the raw body first; each `X-GitHub-Delivery` is recorded once (`WebhookDelivery`), so redeliveries do nothing. A failed `workflow_run.completed` on a connected repo queues `agent.start_from_webhook`, which re-checks the guards (§9) and creates the investigation. `installation` suspend/unsuspend/deleted and `installation_repositories` removed update the stored rows.

### 3.3 Investigation data
Each investigation stores: repository, workflow run ID (+ attempt), workflow name, branch, commit SHA, failure logs (redacted), status and status history, structured root cause analysis, proposed patch(es), validation result, PR URL, agent execution metadata, and created/started/completed timestamps.

### 3.4 Root cause analysis
The agent analyzes logs, picks out error messages and stack traces, retrieves relevant files and explains the failure in plain language. It must not generate a fix without enough evidence. Output is structured:

```json
{
  "error_type": "ImportError",
  "root_cause": "A module import path is incorrect.",
  "affected_files": ["src/app.py"],
  "explanation": "The application imports a module using an outdated path.",
  "confidence": 0.91
}
```

Confidence is an estimate, not a guarantee. Below a configurable threshold (default 0.5) the investigation ends as `unable_to_fix` with the analysis shown.

### 3.5 Patch generation
- Unified diff limited to relevant files; no unnecessary refactoring.
- No changes to CI configuration (`.github/**`) unless the root cause is in it.
- Rejected before running: paths outside the repo, secrets/key files, changes that disable tests (`skip`, `xfail`, deleted tests), more than 5 files or 200 changed lines.
- The patch must apply cleanly (`git apply --check`) in the temporary workspace before any test runs.

### 3.6 Sandbox validation
Steps: apply the patch → install permitted dependencies → run the failing check (the CI step's command if it's an allowlisted pytest/ruff/flake8/mypy command, otherwise `python -m pytest -q`; bare `pytest`/`flake8`/`mypy` run as `python -P -m <tool>` so they use the venv's interpreter) → capture stdout/stderr and exit code → decide pass/fail.

On the first attempt the same check also runs **without** the patch (baseline). If the baseline already passes, the failure isn't reproducible in the sandbox, and the investigation ends as `unable_to_fix` rather than "fixing" an environment problem.

Implementation (Phase 3): one fresh container per run, created with the Docker SDK by the sandbox worker. The patched workspace arrives as a tarball on a volume shared with the agent worker and is copied into a size-capped tmpfs (`/work`). Dependencies go into a venv on another size-capped tmpfs (`/deps`) while the container is on the sandbox network; the network is then disconnected before the check runs. Each phase runs under `timeout`, with an outer watchdog. The sandbox worker creates the `buildfix-sandbox` bridge network on the host daemon if it's missing (Compose doesn't manage it, because the daemon, not Compose, creates sandbox containers). The runner image is flattened so containers inherit no environment variables from the base image.

Requirements:
- Runs in throwaway Docker containers, separate from the Django app. Only the sandbox worker talks to Docker.
- No application secrets, GitHub keys/tokens or LLM keys inside the sandbox.
- Non-root user, `--cap-drop=ALL`, `no-new-privileges`, no privileged containers, no host-sensitive mounts (only the temp workspace).
- CPU, memory, PID, disk and wall-clock limits.
- Restricted network: dependency install only; the container is disconnected from all networks before tests run. (An egress allowlist proxy is postponed in the MVP.)
- Disk limit: `/work`, `/deps` and `/tmp` are size-capped tmpfs mounts on a read-only root filesystem.
- Workspaces are deleted afterwards.
- Docker alone is not a complete security boundary. Before accepting arbitrary public repositories, move the sandbox to a dedicated host and add stronger isolation (e.g. gVisor).
- **The Docker socket is root-equivalent access to its host.** Only the sandbox worker mounts it; the API and agent worker never do. Treat the sandbox worker's host as privileged. Until execution moves to a dedicated hardened host, run only repositories you trust (your own, or a demo repo).

### 3.7 Pull requests
On success: create branch `buildfix/<investigation-id>-<short-sha>` (plus `-r<n>` on manual retries), commit, and open a PR with the failure summary, root cause, fix explanation and test results. Never auto-merge, never push to existing branches.

**How (Phase 4):** the commit is built with GitHub's Git Data API on top of the failing commit:
1. Create a tree with the patched files.
2. Create a commit whose parent is the failing commit.
3. Create the ref, then the PR.

Nothing is pushed with git, and no token is written to disk. The PR's base is the branch that failed. It's idempotent: there's one `PullRequest` per investigation, and an existing `buildfix/` branch is reused only if it holds exactly our tree on top of the failing commit. The client refuses to create refs or PRs from any branch outside `buildfix/`. Model-written text in the PR body is redacted, `@`-mentions are neutralized, and the body is capped. A 403 from GitHub fails the investigation with "the GitHub App lacks write permission".

On failure: record it and retry patch generation, up to **3 attempts** in total, then stop and show the failed validation output.

### 3.8 Dashboard pages
- **Dashboard:** connected repositories, total investigations, successful fixes, failed investigations, recent activity.
- **Repository:** details, investigation history, workflow failures.
- **Investigation detail:** workflow logs, root cause analysis, agent execution status, proposed patch, validation output, PR link.
- **Settings:** GitHub App connection, user account settings.

Status updates via polling. No WebSockets.

**Frontend architecture (Phase 5):**
- Next.js serves the UI and proxies `/api/*` to Django, so the browser talks to one origin. The Django session cookie and CSRF token work unchanged, with no CORS and no tokens in JavaScript storage.
- API types are generated from `openapi.yaml`.
- An investigation page polls every 3 s until it reaches a final status.
- Repo, log and model text is always rendered as plain text, and external links go only to `https://github.com/`.
- After a GitHub App install, the callback redirects to the frontend's Settings page.

**End-to-end acceptance (Phase 5):** the E2E test is the full user journey: Register → Install GitHub App → Connect repository → Trigger failed workflow → Watch investigation → See validated PR.
- **Automated (CI):** real UI, API, workers and Docker sandbox. GitHub is replaced by a stub container, and OpenAI by recorded answers. Both are allowed only by a dedicated `e2e` settings module.
- **Real run:** the same journey once against real GitHub and OpenAI, with the owner present.

## 4. LangGraph agent

### 4.1 Nodes and flow
```
fetch_failure_logs → analyze_logs → retrieve_repository_context → identify_root_cause
  ├─ low confidence / no evidence ──────────────────────────────→ finalize_investigation (unable_to_fix)
  → generate_patch → apply_patch → validate_patch → evaluate_validation
       ├─ pass → create_pull_request → finalize_investigation (completed)
       └─ fail → retry_patch → generate_patch …   (max 3 patch attempts)
                    └─ limit reached ───────────────→ finalize_investigation (unable_to_fix)
Unhandled error in any node → finalize_investigation (failed)
```

**Validation (Phase 3):** `apply_patch` applies the normalized patch to a copy of the workspace with plain `git apply`. `validate_patch` queues a sandbox job and pauses the graph (LangGraph `interrupt()`); the agent task ends. When the sandbox job stores its `SandboxRun` results, it re-queues the agent, which resumes from the checkpoint. `evaluate_validation` then decides: passed, retry with the test output as feedback, or `unable_to_fix` (baseline passed, dependencies wouldn't install, or attempts exhausted). A passed validation continues to `create_pull_request` (Phase 4), which moves the investigation to `creating_pr`, then `completed`.

**Interim (Phase 2, superseded by Phase 3):** there's no sandbox yet, so the graph stops after a patch passes the patch rules and `git apply --check`. The investigation is left in `validating` with the reason "patch ready; awaiting sandbox validation". Retries in Phase 2 cover only patches that are rejected or don't apply. Phase 3 adds the validation nodes after this point.

### 4.2 Typed state
`investigation_id, repository_id, workflow_run_id, logs, repository_context, error_analysis, root_cause, confidence, proposed_patch, validation_output, validation_status, retry_count, pull_request_url, final_status`.

### 4.3 Agent rules
- LLM outputs are Pydantic-validated structured data.
- Tools given to the model are **read-only** inspection of the checked-out workspace (list files, read file, search). The model never gets tools that write files, run commands, or call GitHub. Code decides every action.
- Logs and repository content are untrusted input (prompt injection): passed in delimited blocks; instructions inside them are ignored.
- Secrets are redacted from logs before they reach the LLM, the database or application logs.
- Tool use is bounded: at most 15 tool calls per investigation, capped output per call, paths confined to the workspace.
- Repository files come from the GitHub tarball at the failing commit, extracted into a temporary workspace with traversal, symlink and size checks. Nothing from the repo is executed outside the sandbox. `git apply --check` (our binary, no shell, no hooks) only checks that a diff applies.
- Every node writes an `AgentExecution` row (status, timing, error, token usage).
- Graph state is checkpointed in Postgres so investigations survive restarts.

## 5. Django architecture

```
backend/apps/
  core/                health endpoint, pagination
  accounts/            email-login User, auth API
  organizations/       Organization, OrganizationMember, tenancy helpers
  github_integration/  GitHubInstallation (+ App client, install flow, webhooks in Phase 4)
  repositories/        Repository
  investigations/      Investigation, StatusChange, ProposedFix, AgentExecution, status machine, API
  pull_requests/       PullRequest
  agent_service/       LangGraph agent (Phase 2)
  sandbox_service/     Docker sandbox (Phase 3)
```

### 5.1 Models

| Model | Key fields | Constraints |
|---|---|---|
| User | email (login), password, first/last name, created_at, updated_at | email unique |
| Organization | name, owner, created_at | — |
| OrganizationMember | organization, user, role (owner/admin/developer), created_at | unique (organization, user) |
| GitHubInstallation | organization, installation_id, account_login, account_type, suspended_at | installation_id unique |
| Repository | organization, installation, github_repository_id, name, full_name, default_branch, is_active | github_repository_id unique |
| Investigation | repository, workflow_run_id, run_attempt, workflow_name, branch, commit_sha, failure_logs, status, status_reason, error_type, root_cause, affected_files, explanation, confidence, retry_count, run_number (Phase 3: bumped on manual retry), created_at, started_at, completed_at | unique (repository, workflow_run_id): no duplicate investigations per run; indexes on status, created_at |
| StatusChange | investigation, from_status, to_status, reason, created_at | every transition persisted |
| ProposedFix | investigation, run_number, attempt_number, patch (unified diff, normalized hunk counts), explanation, files_changed, validation_status, validation_output, exit_code, created_at | unique (investigation, run_number, attempt_number), so a manual retry keeps earlier attempts |
| SandboxRun (Phase 3) | investigation, proposed_fix (null for baseline), attempt_number, kind (baseline/patched), command, install_command, phase reached, exit_code, timed_out, output_tail (redacted), junit summary, image, duration_ms, created_at, finished_at | unique (investigation, attempt_number, kind) |
| PullRequest | investigation, proposed_fix, number, url, branch_name, base_branch, status, created_at | one per investigation |
| WebhookDelivery (Phase 4) | delivery_id, event, action, outcome, received_at | delivery_id unique: redeliveries are no-ops |
| AgentExecution | investigation, node_name, attempt_number, status, input_summary, output_summary, error, token_usage, started_at, finished_at, duration_ms | — |

Users see only data from organizations they belong to. Every signup creates a personal organization.

## 6. API

Base path `/api/`. Session-cookie auth with CSRF. Lists are paginated; inputs validated; everything is org-scoped.

| Method | Endpoint | Phase |
|---|---|---|
| GET | `/api/health/` | 0 |
| GET | `/api/auth/csrf/` | 1 |
| POST | `/api/auth/register/` | 1 |
| POST | `/api/auth/login/` | 1 |
| POST | `/api/auth/logout/` | 1 |
| GET / PATCH | `/api/auth/me/` | 1 |
| GET | `/api/repositories/`, `/api/repositories/{id}/` | 1 |
| GET | `/api/investigations/?repository=&status=` | 1 |
| GET | `/api/investigations/{id}/` | 1 |
| GET | `/api/investigations/{id}/logs/` | 1 |
| GET | `/api/pull-requests/`, `/api/pull-requests/{id}/` | 1 |
| GET | `/api/dashboard/` | 1 |
| POST | `/api/investigations/{id}/retry/` (only from `failed`/`unable_to_fix`; resets to `pending`, new `run_number`, keeps history) | 3 |
| GET | `/api/github/install/`, `/api/github/callback/` | 4 |
| GET | `/api/github/installations/`, `/api/github/installations/{id}/repositories/` (repos the App can see, with a `connected` flag) | 4 |
| POST | `/api/repositories/connect/` | 4 |
| DELETE | `/api/repositories/{id}/` | 4 |
| POST | `/api/webhooks/github/` | 4 |

## 7. Investigation status lifecycle

Statuses: `pending, fetching_logs, analyzing, generating_patch, validating, retrying, creating_pr, completed, failed, unable_to_fix`.

```
pending → fetching_logs → analyzing → generating_patch → validating → creating_pr → completed
                                  │                │              │
                                  │                └→ retrying ←──┘   (patch didn't apply / tests failed)
                                  │                     └→ generating_patch   (if attempts < 3)
                                  └→ unable_to_fix      (low confidence; or retrying with attempts exhausted;
                                                          also from generating_patch / validating)
any non-final status → failed   (unhandled error)
```

- Final: `completed`, `failed`, `unable_to_fix`.
- Every transition is persisted as a `StatusChange` row, through one function that refuses invalid or stale (concurrent) transitions.
- A periodic task (Celery beat, every 5 min) marks investigations with no status change for 30 minutes, and no sandbox job still running, as `failed`. Nothing silently disappears.
- A manual retry is the only way out of a final status: `failed`/`unable_to_fix` → `pending`, recorded as a `StatusChange`.

## 8. Deployment (MVP)

One EC2 instance running Docker Compose:

- Services: `api` (Django + gunicorn), `frontend` (Next.js), `worker` (Celery: agent), `sandbox-worker` (Celery: sandbox, the only service with the Docker socket), `redis`, and `postgres` (or Amazon RDS when budget allows).
- Caddy (or nginx) on the instance for HTTPS with Let's Encrypt.
- S3 for investigation logs and artifacts; ECR for images; CloudWatch for logs (awslogs driver) and basic alarms; IAM instance role with least privilege; secrets in SSM Parameter Store (SecureString).

**Postponed:** ECS/Fargate, ALB, Multi-AZ, Auto Scaling, ElastiCache, NAT Gateway, egress proxy, X-Ray, advanced OpenTelemetry, Kubernetes, microservices.

## 9. Security requirements
- Verify GitHub webhook signatures (HMAC-SHA256, constant-time).
- Idempotent webhooks (delivery ID); no duplicate investigations per workflow run.
- Least-privilege IAM and GitHub App permissions; access limited to installed repositories.
- HTTPS everywhere; RDS/S3 encryption at rest.
- GitHub App private key and LLM keys only in env/SSM; never logged, never in prompts, never in the sandbox. Installation tokens are short-lived and never stored.
- Validate all API inputs; rate-limit auth endpoints and the webhook.
- Outbound HTTP from workers goes only to allowlisted hosts (GitHub API, codeload, GitHub's log-storage redirect hosts, OpenAI). Downloads have size caps.
- Sandbox restrictions (§3.6). PRs only from validated patches; never merge.
- Loop guard: ignore failed runs on `buildfix/*` branches, runs triggered by our bot, and runs from forks.

## 10. Non-functional requirements
- **Reliability:** idempotent webhooks; Celery `acks_late` with safe retries; agent failures recorded; LangGraph checkpoints so runs survive restarts.
- **Performance:** webhook responds in under 3 s; all agent work is asynchronous; dashboard requests never wait on the agent.
- **Maintainability:** modular Django apps, typed Python (strict mypy), env-based config, clear separation between API, agent, sandbox and GitHub code, unit and integration tests.

## 11. Phases

| # | Phase | Contents |
|---|---|---|
| 0 | Project structure | uv, Django skeleton, Celery queues, Docker Compose, CI (done) |
| 1 | Backend foundation | Postgres, auth, models, status machine, basic REST APIs, tests |
| 2 | Agent | LangGraph, GitHub log + repo retrieval, log analysis, root cause, patch generation, Celery status tracking (no sandbox, no PRs) |
| 3 | Validation | Docker sandbox, patch application, pytest, retry logic |
| 4 | GitHub integration | Install flow, repo connection, webhooks, PR creation (log retrieval lands in Phase 2) |
| 5 | Frontend | Next.js dashboard, repositories, investigation detail, status polling |
| 6 | Deployment | Docker Compose on EC2, RDS, S3, ECR, IAM, CloudWatch |
| 7 | Hardening | Sandbox security, rate limiting, failure handling, demo repo, docs |

## 12. Acceptance criteria
1. A user can register and log in.
2. A user can connect a GitHub repository.
3. BuildFix detects a failed GitHub Actions workflow.
4. The failure logs are retrieved.
5. The agent identifies the probable root cause.
6. The agent generates a patch.
7. The patch is applied in an isolated workspace.
8. Tests run in the sandbox.
9. A successful patch results in a GitHub PR.
10. A failed patch is reported clearly.
11. The investigation is visible in the dashboard.
12. The user can review and merge the PR manually.
13. The application can be deployed to AWS EC2.

## 13. Not in the MVP
Other languages (JS, Java, Go, …), auto-merge, multi-agent, advanced RAG, code-review or test-generation agents, self-hosted enterprise, ECS/Fargate, multi-region, advanced analytics, billing.

## 14. Working rules (for Claude Code)
Build incrementally, one phase at a time. Explain the plan before each phase. Implement only the current phase, with tests. No unnecessary dependencies, no microservices, no postponed AWS infrastructure, no mocks for core functionality unless asked. Configuration via env vars; secrets out of git. Keep the README current and add a docs.md entry after each phase.
