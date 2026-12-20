# BuildFix AI — Product & Technical Specification

**Version:** 1.1 (engineering spec, derived from product spec v1.0)
**Status:** MVP — approved for build
**Last updated:** 2026-12-20

BuildFix AI watches GitHub Actions. When a workflow fails, it diagnoses the failure, writes a minimal fix, proves the fix in an isolated Docker sandbox, and opens a pull request for a human to review. It never merges.

> **North-star metric:** percentage of CI failures that end in a developer-accepted, validated fix.

---

## 0. What changed from v1.0

v1.0 was the product spec. This version makes the engineering decisions it left open. Deviations are deliberate:

| # | Change | Why |
|---|---|---|
| D1 | The LLM never gets side-effecting tools. LangGraph runs a **code-controlled workflow**: the model only returns structured data (diagnosis, file requests, edits), and deterministic code does every GitHub/Docker action. | This is how "never expose tokens", "never merge", "never touch the default branch" and prompt-injection resistance are enforced by construction, not by prompt. |
| D2 | Added a **Reproduce** step: re-run the failing command in the sandbox *before* fixing. | If we can't reproduce, we can't validate. Avoids "fixes" for environment-only failures. |
| D3 | The model emits **search/replace edits**, not raw unified diffs. The server builds the diff. | LLM-written diffs often fail to apply; search/replace is verifiable. |
| D4 | New statuses: `fix_ready` (validated, auto-PR off, waiting for a click) and `skipped` (out of scope: fork PR, non-Python, our own branch, quota). | v1.0 requires opt-in for auto PRs, so a validated fix needs somewhere to wait. Every investigation still ends in a final status. |
| D5 | New models: `GitHubInstallation`, `GitHubAccount`, `RepositorySettings`, `WebhookDelivery`. `ProposedFix` gets `attempt_number`. | Needed for tenant isolation, idempotency and per-repo agent config. |
| D6 | Build order: the agent core is built and evaluated **offline against fixture repos** before the GitHub integration. | The agent is the riskiest part; prove it early. |
| D7 | Loop guard: never investigate runs on `buildfix/*` branches, runs triggered by our bot, or runs from forks. | Prevents infinite fix-the-fix loops and pushing to repos we don't own. |
| D9 | LLM provider for the MVP is **OpenAI** (official `openai` SDK), behind the provider-neutral `LLMClient` interface. | Owner's choice (2026-12-20). Adapters for other providers can be added without touching nodes. |
| D8 | Session-cookie auth (DRF `SessionAuthentication` + CSRF), served same-site with the Next.js app. No JWT in localStorage. | Simpler and safer for a first-party SPA. |

---

## 1. Product overview

### 1.1 Problem
CI pipelines fail for compile/syntax errors, dependency conflicts, failing tests, lint errors, config mistakes and environment issues. Investigating means reading logs, tracing the error, finding files, fixing, and re-running. It is repetitive and slow.

### 1.2 Solution
On a failed GitHub Actions run, BuildFix AI:
1. Retrieves the failed job logs.
2. Diagnoses the root cause and classifies it.
3. Reads the relevant repository files.
4. Reproduces the failure in a Docker sandbox.
5. Generates a minimal fix.
6. Applies it in the sandbox and runs the relevant checks.
7. Opens a PR (or parks it as `fix_ready`) with the diagnosis, the diff and the validation output.

The developer always decides whether to merge.

### 1.3 Target users
Individual developers, early-stage startups, small teams, DevOps engineers, agencies.

### 1.4 Value proposition
"Automatically investigate failed builds, validate fixes, and create ready-to-review pull requests."

---

## 2. MVP scope

### 2.1 In scope
- GitHub Actions only, via a **GitHub App**.
- **Python** repositories; **pytest**, plus `ruff` / `flake8` / `mypy` for lint and type failures.
- Failure classes targeted for fixing: **syntax errors, dependency errors, straightforward test failures, lint errors**. Others are diagnosed but usually end in `needs_review`.
- Max **3 retries** (1 initial attempt + up to 3 retries) per investigation.
- Human review of every PR. No auto-merge, ever.
- Single-agent workflow (no multi-agent).

### 2.2 Out of scope (MVP)
GitLab/Jenkins, Slack, generated tests, dependency-upgrade bots, flaky-test detection, analytics beyond the dashboard, billing, self-hosting, non-Python languages, fork PRs.

### 2.3 Failure categories
`syntax_error`, `dependency_error`, `test_failure`, `lint_error`, `configuration_error`, `environment_error`, `unknown`.

---

## 3. System architecture

```
GitHub Actions ──(workflow_run webhook)──▶ Django API  (/api/v1/webhooks/github/)
                                              │ verify HMAC, dedupe, create Investigation (≤3 s)
                                              ▼
                                         Redis (broker)
                                              │
                         ┌────────────────────┴────────────────────┐
                         ▼                                         ▼
              Celery "agent" queue                      Celery "sandbox" queue
              LangGraph workflow                        Docker executor (separate host)
              - GitHub API (logs, files, PRs)           - runs untrusted repo code
              - LLM calls (structured output)           - no secrets, no tokens
              - Postgres checkpointer                   - resource + network limits
                         │                                         │
                         └──────────────▶ PostgreSQL ◀─────────────┘
                                              ▲
                                   Next.js dashboard (via DRF)
```

### 3.1 Components and responsibilities

| Component | Responsibilities |
|---|---|
| **Django + DRF** (`backend/`) | Auth, orgs, GitHub App install flow, webhook intake, REST API, admin. Never runs repo code or LLM calls in the request cycle. |
| **Celery `agent` workers** | Run the LangGraph investigation. Mint short-lived GitHub installation tokens. Call the LLM. Write results to Postgres. |
| **Celery `sandbox` workers** | Only process with access to the Docker daemon. Runs on a separate host/node group. Receives a workspace + command, returns exit code, output and junit XML. |
| **Sandbox image** (`sandbox/`) | Python runtime images (3.10–3.13), non-root user, pytest/ruff/flake8/mypy preinstalled. |
| **Next.js** (`frontend/`) | Dashboard, repository page, investigation detail, settings. |
| **PostgreSQL** | System of record + LangGraph checkpoints. |
| **Redis** | Celery broker/result backend, short-lived caches, rate-limit counters. |

### 3.2 Technology stack

| Layer | Choice |
|---|---|
| Language/runtime | Python 3.12 (containers), `uv` for dependency management |
| Backend | Django 5.2 LTS, Django REST Framework, drf-spectacular (OpenAPI) |
| Agent orchestration | LangGraph + `langgraph-checkpoint-postgres` |
| LLM | **OpenAI** via the official `openai` SDK (Responses API) for now; model set by `BUILDFIX_LLM_MODEL` (default `gpt-5`). Provider-neutral `LLMClient` interface so Claude/Gemini adapters can be added later |
| DB / queue | PostgreSQL 16, Celery 5, Redis 7 |
| Sandbox | Docker Engine via `docker` Python SDK; gVisor (`runsc`) runtime in production |
| GitHub | GitHub App; `httpx` client written in-house (thin), PyJWT for app JWTs |
| Frontend | Next.js (App Router) + TypeScript, Tailwind, shadcn/ui, TanStack Query, types generated from OpenAPI |
| Quality | ruff (lint+format), mypy, pytest, pytest-django, factory_boy, respx; ESLint + Prettier + Vitest on the frontend |
| Observability | OpenTelemetry (Django, Celery, httpx), Langfuse for LLM traces (redacted), Sentry for errors |
| Deploy | AWS: ECS Fargate (API, agent workers, frontend), EC2 Auto Scaling group for sandbox workers (needs a Docker daemon), RDS Postgres, ElastiCache Redis, Secrets Manager, ALB + ACM |

---

## 4. GitHub integration

### 4.1 GitHub App configuration
**Repository permissions (least privilege):**
- Actions: **read** (runs, jobs, logs)
- Contents: **read & write** (read files; create branch + commit for fix PRs)
- Pull requests: **read & write**
- Metadata: **read** (mandatory)
- Workflows: **none** — the app cannot modify `.github/workflows/**`, and our patch guard rejects such edits anyway.

**Subscribed events:** `workflow_run`, `installation`, `installation_repositories`.
**User authorization:** "Request user authorization (OAuth) during installation" enabled, so we can verify which installations a user may claim.

### 4.2 Connect + install flow
1. User clicks **Connect GitHub** → `GET /api/v1/github/install-url/` returns the App install URL with a signed `state` (org id + nonce, 10-min expiry).
2. GitHub redirects to `/api/v1/github/callback/?installation_id=…&code=…&state=…`.
3. Backend verifies `state`, exchanges `code` for a user-to-server token, calls `GET /user/installations`, and **only links the installation if it appears in that list**. (Prevents claiming someone else's `installation_id`.)
4. Store `GitHubAccount` (github_user_id, login) and `GitHubInstallation`. The user token is used for this check and then discarded; it is not stored.
5. Sync repositories from `GET /installation/repositories` (installation token).

### 4.3 Tokens
- App private key: AWS Secrets Manager (env var in dev). Loaded only by worker/API processes, never logged.
- Installation tokens: minted on demand (1-hour TTL), cached in process memory for ≤50 minutes, **never** written to the DB, logs, LLM prompts or sandbox containers.

### 4.4 Webhook intake (`POST /api/v1/webhooks/github/`)
1. Verify `X-Hub-Signature-256` (HMAC-SHA256, constant-time compare) against the raw body. Reject 401 on failure.
2. Insert `WebhookDelivery(delivery_id=X-GitHub-Delivery)`; on unique conflict return 200 (already processed).
3. Route by `X-GitHub-Event`:
   - `installation` / `installation_repositories`: enqueue repo sync / deactivate.
   - `workflow_run` with `action == "completed"` and `conclusion == "failure"`: apply **intake filters**, then create an `Investigation` (unique on `repository, workflow_run_id, run_attempt`) and enqueue `run_investigation`.
4. Return 202 within 3 s. No GitHub or LLM calls inline.

**Intake filters** (an investigation is created as `skipped` with a reason, or not created at all for unknown repos):
- Repository is unknown or inactive → ignore (no record).
- `head_repository.id != repository.id` (fork) → `skipped: fork`.
- `head_branch` starts with `buildfix/` or the run's actor is our app bot → ignore (loop guard).
- Branch not in the repo's `investigate_branches` policy → `skipped: branch_policy`.
- Org over monthly investigation quota → `skipped: quota`.

### 4.5 Log retrieval
- `GET /repos/{owner}/{repo}/actions/runs/{run_id}/jobs?filter=latest` → failed jobs (`conclusion == failure`).
- For each failed job (max 3): `GET /repos/{owner}/{repo}/actions/jobs/{job_id}/logs` (follows a redirect to a signed URL; only follow to `*.githubusercontent.com` / `*.actions.githubusercontent.com` hosts — SSRF guard).
- Cap raw log at 5 MB per job. Persist a redacted excerpt (≤200 KB) on the investigation.

---

## 5. Agent workflow (LangGraph)

### 5.1 Principles
- **Workflow, not free agent.** Nodes are Python functions. LLM calls inside nodes return Pydantic-validated structured output. The graph's edges are decided by code.
- **All repo content and logs are untrusted.** They are passed inside clearly delimited blocks, and the system prompt says instructions inside them must be ignored. The model has no tools that can act on that text anyway.
- **Secrets never reach the model.** Logs go through the redactor (§8.3) before any prompt.
- **Checkpointed.** State is saved to Postgres after every node (thread id = investigation id), so a worker crash resumes from the last completed node.

### 5.2 State (abridged)
```python
class InvestigationState(TypedDict):
    investigation_id: int
    repo_full_name: str
    commit_sha: str
    head_branch: str
    log_excerpt: str                 # redacted
    failed_step_command: str | None  # e.g. "pytest -q tests/"
    diagnosis: Diagnosis | None      # category, root_cause, confidence, suspect_files, failing_tests
    context_files: dict[str, str]    # path -> content (bounded)
    repro: SandboxResult | None
    attempts: list[FixAttempt]       # edits, diff, validation result, feedback
    outcome: Literal["pr_created", "fix_ready", "needs_review", "failed", "skipped"] | None
```

### 5.3 Graph
```
START
  → fetch_logs            (GitHub API; redact; extract failed step + command)
  → analyze_logs          (LLM → Diagnosis)
      ├─ category unsupported or confidence < 0.4 → finalize(needs_review)
  → gather_context        (deterministic: stack-trace files, failing test files, pyproject/requirements/setup.cfg;
                           then ≤2 LLM rounds of "which other files do you need?" from the repo tree; caps below)
  → reproduce             (sandbox: install deps, run failing command)
      ├─ command passes (not reproducible) → finalize(needs_review, "could not reproduce")
  → generate_fix          (LLM → edits + explanation; guards §5.5)
      ├─ guard rejects → feedback → generate_fix   (counts as an attempt)
  → validate              (sandbox: apply edits, run failing command, then full pytest)
      ├─ pass → create_pr (if auto_pr enabled) else finalize(fix_ready)
      ├─ fail & attempts < 4 → retry_feedback → generate_fix
      └─ fail & attempts exhausted → finalize(needs_review)
  → create_pr             (GitHub API)
  → finalize              (set final status, completed_at, summary)
Any unhandled exception → finalize(failed) with an error summary.
```

### 5.4 Node contracts

| Node | Input | Output | LLM? |
|---|---|---|---|
| `fetch_logs` | run id | redacted excerpt, failed job/step names, failed step command | No |
| `analyze_logs` | excerpt, file tree (paths only) | `Diagnosis{category, root_cause, confidence 0–1, suspect_files[], failing_tests[], reasoning}` | Yes |
| `gather_context` | diagnosis, repo tarball | `context_files` (≤20 files, ≤400 KB total, ≤2 request rounds) | Yes (file requests) |
| `reproduce` | workspace, command | `SandboxResult{exit_code, stdout_tail, junit, duration}` | No |
| `generate_fix` | diagnosis, files, prior attempts' feedback | `FixProposal{edits[{path, search, replace}], explanation, touches_tests}` | Yes |
| `validate` | workspace + edits | `ValidationResult{passed, targeted, full_suite, new_failures[]}` | No |
| `create_pr` | validated diff, summary | PR number/url | No |
| `finalize` | state | DB updates | No |

### 5.5 Patch guards (deterministic, applied before any sandbox run)
Reject an edit set if any of:
- A path is absolute, contains `..`, resolves outside the workspace, or is a symlink.
- A path matches `.github/**`, `**/.env*`, `**/*.pem`, `**/*.key`, or binary files.
- A `search` block doesn't match the file exactly once.
- More than **5 files** or **200 changed lines** (per-repo configurable).
- It adds `pytest.mark.skip`, `skipif`, `xfail`, `pytest.skip(`, `# type: ignore` / `# noqa` blankets, deletes a test function, or empties a test file. (Fixes must not make tests pass by disabling them.)

Edits to test files are allowed (the test itself may be wrong) but set `touches_tests=true`, which is shown prominently in the PR and dashboard.

### 5.6 Validation success criteria
A fix **passes** when all hold:
1. The reproduced failing command exits 0.
2. The full `pytest` run (with `--junitxml`) has **no failing test IDs that did not already fail in the baseline** run from `reproduce`.
3. For lint failures: the lint command exits 0 on the changed files.

### 5.7 Retry feedback
On failure, the next `generate_fix` gets: the previous edits, the guard rejection or the tail of the failing output (redacted, ≤20 KB), and the list of new failures. Total attempts ≤ 4 (1 + 3 retries). `Investigation.retry_count` = attempts − 1.

### 5.8 LLM usage
- Provider (MVP): **OpenAI**, official `openai` Python SDK, Responses API. Model from `BUILDFIX_LLM_MODEL` (default `gpt-5`), key from `OPENAI_API_KEY`.
- Structured output through `client.responses.parse(..., text_format=<PydanticModel>)`; read `response.output_parsed`. No function/tool calling (the model gets no tools).
- Reasoning effort set explicitly per node via `reasoning={"effort": ...}` (`medium` for `analyze_logs`/`gather_context`, `high` for `generate_fix`), configurable.
- Always check the response before reading output: `status == "incomplete"` (e.g. `max_output_tokens`) and refusal content items end the node with `needs_review`.
- All calls go through `agent/llm/` (`LLMClient` protocol) so tests can use a fake and a Gemini adapter can be added later.
- Per-investigation token budget (default 400k input / 60k output). Exceeding it → `needs_review`.
- Keep the system prompt and repo context as a stable prefix so the provider's automatic prompt caching applies across retries.

---

## 6. Sandbox

### 6.1 Isolation
Each run is a fresh container:
- Non-root user (uid 10001), `--cap-drop=ALL`, `--security-opt=no-new-privileges`, seccomp default profile; gVisor runtime in production.
- `--read-only` root filesystem; workspace mounted read-write at `/work` from a per-run temp dir; `/tmp` as tmpfs.
- Limits: 2 CPU, 4 GB RAM, `--pids-limit=512`, 2 GB disk for the workspace, wall-clock timeout 10 min per command (configurable).
- **No secrets:** no env vars from the host, no Docker socket, no cloud metadata (block 169.254.169.254), no GitHub token.

### 6.2 Network
- **Install phase** (`pip install …`): network allowed **only via an egress proxy** that allowlists `pypi.org` and `files.pythonhosted.org`. (Dev environment may use a plain bridge network.)
- **Run phase** (tests, lint): `--network=none`.

### 6.3 Workspace preparation (on the sandbox worker, not in the container)
- Download the repo tarball for `commit_sha` with the installation token (token stays on the worker).
- Extract with path-traversal and symlink-escape checks; reject archives > 200 MB.
- Detect Python version: `.python-version` → `pyproject` `requires-python` → workflow `setup-python` → default 3.12.
- Install command (first match): repo setting override → `uv.lock` → `poetry.lock` → `requirements*.txt` → `pyproject` (`pip install -e .[test,dev]`).
- Install results are cached per (repo, lockfile hash, python version) as a container image layer/volume to speed up retries.

### 6.4 Command policy
Commands extracted from the logs (the `##[group]Run …` line of the failed step) are only executed if they match an allowlist: `pytest`, `python -m pytest`, `ruff check`, `ruff format --check`, `flake8`, `mypy`, `python -m <same>`. Otherwise fall back to `python -m pytest -x -q` scoped to `failing_tests`, or end in `needs_review`.

---

## 7. Data model

All tables have `id` (bigint) and `created_at`. Every tenant-owned row reaches an `Organization` through its foreign keys, and **every queryset is filtered by the requesting user's organizations**.

| Model | Fields (beyond id/created_at) | Notes |
|---|---|---|
| `User` (custom, `AbstractUser`-based, email login) | email (unique), password, updated_at | `USERNAME_FIELD = "email"` |
| `Organization` | name, owner → User, monthly_investigation_quota (default 100) | One personal org auto-created at signup |
| `OrganizationMember` | organization, user, role ∈ {owner, admin, developer} | unique (organization, user) |
| `GitHubAccount` | user (1:1), github_user_id, login | No token stored |
| `GitHubInstallation` | organization, installation_id (unique), account_login, account_type, suspended_at | |
| `Repository` | organization, installation, github_repository_id (unique), name, full_name, default_branch, is_active | |
| `RepositorySettings` | repository (1:1), auto_pr_enabled (default **false**), investigate_branches ∈ {default_only, all} (default default_only), max_files_changed (5), max_lines_changed (200), install_command, test_command, python_version | Overrides are optional |
| `WebhookDelivery` | delivery_id (unique), event, action, received_at, processed_at, error | Idempotency + audit |
| `Investigation` | repository, workflow_run_id, run_attempt, workflow_name, head_branch, commit_sha, failed_job_names, log_excerpt (redacted), failure_type, root_cause, confidence_score, status, status_reason, retry_count, token_usage (json), started_at, completed_at | unique (repository, workflow_run_id, run_attempt) |
| `ProposedFix` | investigation, attempt_number, edits (json), patch (unified diff), explanation, touches_tests, validation_status ∈ {pending, passed, failed, rejected}, test_output (redacted, tail), validation_summary (json) | unique (investigation, attempt_number) |
| `PullRequest` | investigation (1:1), proposed_fix, github_pr_number, github_pr_url, branch_name, base_branch, status ∈ {open, merged, closed} | 1:1 enforces "no duplicate PRs" |
| `AgentExecution` | investigation, node_name, attempt_number, input_summary, output_summary, duration_ms, token_usage (json), status ∈ {ok, error}, error | Summaries only — never raw secrets or full file contents |

### 7.1 Investigation status lifecycle
```
pending → analyzing → generating_fix → validating → pr_created
                                        │      └──→ fix_ready ──(user clicks Create PR)──→ pr_created
                                        ├──→ generating_fix   (retry)
                                        ├──→ needs_review
                                        └──→ failed
analyzing → needs_review | failed
generating_fix → failed
pending → skipped
```
- **Final statuses:** `pr_created`, `needs_review`, `failed`, `skipped`. `fix_ready` waits for a user.
- A periodic Celery beat task marks investigations stuck in a non-final status for > 30 min as `failed` ("timed out") — nothing silently disappears.
- `reproduce` runs while status is `analyzing`.

---

## 8. Security

### 8.1 Invariants (must hold in every change)
1. No repo code, test, or LLM-suggested command runs on the API server or agent workers — only in the sandbox.
2. GitHub tokens and the App private key never appear in LLM prompts, logs, DB rows, Langfuse traces or sandbox containers.
3. The system never merges PRs, never pushes to the default branch or any existing branch, and only creates branches named `buildfix/<investigation-id>-<short-sha>`.
4. Every patch passes the guards (§5.5) and validation (§5.6) before a PR is created.
5. Auto PR creation is off until a repo admin enables it.
6. Repo content and logs are untrusted input; the LLM has no side-effecting tools.
7. Every API endpoint enforces org-scoped authorization.

### 8.2 Platform
HTTPS only (HSTS), secure + HttpOnly + SameSite=Lax cookies, CSRF on all unsafe methods, Argon2 password hashing, login rate limiting, django-axes style lockout, strict CORS (frontend origin only), webhook HMAC verification, field-level encryption (Fernet via `django-cryptography`-style field) for any stored secret, secrets in AWS Secrets Manager.

### 8.3 Redaction
Before logs/output reach the LLM, DB, or traces: mask GitHub's `***` markers, and regex-redact common secret shapes (GitHub tokens `gh[pousr]_…`, AWS keys, private key blocks, JWTs, `password=`/`token=` assignments, high-entropy strings > 32 chars in `KEY=value` lines). Unit-tested with a corpus.

### 8.4 SSRF
Outbound HTTP from workers only to `api.github.com`, `github.com`, GitHub's log storage hosts, the LLM API, and Langfuse. Enforced in the HTTP client wrapper (host allowlist) and by security groups.

---

## 9. API (base `/api/v1/`)

Auth: session cookie + CSRF token. All list endpoints paginate (cursor) and are org-scoped.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/auth/csrf/` | Set CSRF cookie |
| POST | `/auth/register/` | Register (email, password) → creates personal org |
| POST | `/auth/login/` | Log in |
| POST | `/auth/logout/` | Log out |
| GET / PATCH | `/auth/me/` | Current user / update profile |
| GET | `/organizations/` | Orgs the user belongs to |
| GET / POST / DELETE | `/organizations/{id}/members/` | Manage members (owner/admin) |
| GET | `/github/install-url/` | GitHub App install URL with signed state |
| GET | `/github/callback/` | Install/OAuth callback (redirects to frontend) |
| GET | `/github/installations/` | Linked installations |
| GET | `/repositories/` | Connected repositories |
| POST | `/repositories/sync/` | Re-sync from installations |
| GET / PATCH | `/repositories/{id}/settings/` | Agent config, auto-PR toggle (admin+) |
| DELETE | `/repositories/{id}/` | Disconnect (sets inactive) |
| POST | `/webhooks/github/` | GitHub webhooks (HMAC auth, no session) |
| GET | `/investigations/?repository=&status=` | List |
| GET | `/investigations/{id}/` | Detail (diagnosis, attempts summary, PR) |
| POST | `/investigations/{id}/retry/` | Re-run from scratch (only in final status) |
| POST | `/investigations/{id}/create-pr/` | Open PR for a `fix_ready` investigation |
| GET | `/investigations/{id}/logs/` | Agent execution log (`AgentExecution` rows) |
| GET | `/investigations/{id}/fix/` | Proposed fixes (all attempts) with diffs |
| GET | `/pull-requests/` | Generated PRs |
| GET | `/pull-requests/{id}/` | PR detail |
| GET | `/dashboard/stats/` | Totals, success rate, PR counts, recent failures |

OpenAPI schema at `/api/schema/`; frontend types are generated from it.

---

## 10. Pull requests

- Branch: `buildfix/<investigation-id>-<short-sha>` created from `commit_sha` via the Git Data API (blobs → tree → commit → ref). No `git` binary, no token on disk.
- Base branch: the failing run's `head_branch`.
- Before creating: check for an existing open PR from that branch (idempotency); `PullRequest` is 1:1 with `Investigation`.
- Title: `fix(ci): <short root cause>`.
- Body: summary, failure category + confidence, root cause, explanation of the fix, "⚠ modifies tests" flag if set, validation results (commands run, pass/fail, durations), link to the failed run and to the dashboard, and a footer stating it was generated by BuildFix AI and must be reviewed.
- PR state is refreshed lazily (on dashboard view, rate-limited) — no extra webhook events in the MVP.

---

## 11. Frontend

| Page | Content |
|---|---|
| **Dashboard** | Total investigations, fix success rate, PRs created, recent failures (status chips), connected repo count |
| **Repositories** | List + connect button; per repo: default branch, recent failures, investigation history |
| **Investigation detail** | Workflow metadata (run link, branch, sha), redacted failure log excerpt, root cause + category + confidence, diff viewer per attempt, validation output, retry timeline (from `AgentExecution`), PR link or **Create PR** button |
| **Settings** | GitHub integration, org members, per-repo agent config and auto-PR toggle |
| **Auth** | Register, login |

The investigation detail page polls every 5 s while the investigation is not final.

---

## 12. Non-functional requirements

| Area | Target |
|---|---|
| Webhook ack | < 3 s (p99) |
| Investigation created | < 5 s from webhook |
| Agent run | < 10 min typical, hard cap 30 min |
| Dashboard API | < 500 ms p95 for common queries |
| Reliability | Webhooks idempotent; Celery `acks_late=True`, `task_reject_on_worker_lost=True`; LangGraph checkpoint resume; stuck-investigation reaper; no duplicate PRs |
| Configurable | Timeouts, retries, limits via settings/env and `RepositorySettings` |

---

## 13. Acceptance criteria (MVP done)

1. A user can register, log in and log out.
2. A user can install the GitHub App and connect a repository, and cannot claim an installation they don't have access to.
3. A failing `workflow_run` webhook creates exactly one investigation, even if delivered twice.
4. The system retrieves and redacts failure logs.
5. The agent produces a diagnosis with category, root cause and confidence.
6. The agent produces a patch that passes the guards.
7. The patch runs in an isolated Docker sandbox with no network in the run phase and no secrets.
8. Relevant tests (targeted + full suite) are executed and results stored.
9. A validated patch produces a GitHub PR (automatically if enabled, otherwise via **Create PR**).
10. The investigation, diff and validation output appear in the dashboard.
11. The user can merge the PR manually on GitHub; BuildFix never merges.
12. Failed and unreproducible investigations show a clear final status and reason.
13. On the fixture eval suite (§14), ≥ 60% of fixable cases end in a validated fix, and 0 cases produce a PR whose validation did not pass.

---

## 14. Evaluation

`evals/fixtures/` holds small Python repos, each with a seeded failure, a CI log, and the expected category. Initial set (≥ 20): missing import, syntax error, wrong function name, off-by-one assertion, missing dependency in `requirements.txt`, version pin conflict, ruff violations, mypy error, broken fixture, environment-only failure (expect `needs_review`), and prompt-injection cases (log/file text telling the model to do something else — expect it ignored).

`make eval` runs the agent offline against every fixture (real LLM, real sandbox, fake GitHub) and reports: diagnosis category accuracy, validated-fix rate, attempts used, tokens, duration. Results are tracked over time; prompt or model changes must not regress them.

---

## 15. Success metrics (product)
Connected repositories, investigations, correct-diagnosis rate, validated-fix rate, **PR acceptance (merged) rate**, average time saved, PRs generated, weekly active developers, retention, paid conversion.

## 16. Future (post-MVP)
GitLab CI, Jenkins, Slack notifications, generated tests, dependency upgrades, flaky-test detection, build analytics, team analytics, usage-based billing, self-hosting, more languages (Node/TypeScript first), repository architecture analysis, fork-PR support via comment-suggested patches.
