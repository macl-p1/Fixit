# BuildFix AI — Build Plan

Companion to [SPEC.md](SPEC.md) (what we build) and [docs.md](docs.md) (what each phase actually delivered). This file says **what to build next, in what order, and how we know it's done.**

## Status

| Phase | Title | Status | Result |
|---|---|---|---|
| 0 | Project structure | ✅ Done | Django + Celery + Compose stack, CI, pre-commit |
| 1 | Backend foundation | ✅ Done | Auth, orgs, models, status machine, read APIs |
| 2 | Agent | ✅ Done | Real demo failure diagnosed (confidence 0.98), patch applies |
| 3 | Validation (sandbox) | ✅ Done | Demo fix validated in the sandbox; eval: diagnosis 8/8, validated fixes 6/7. Upgraded 2026-12-21: test-failure diff (per-test results, `passed_with_preexisting_failures`) |
| 4 | GitHub integration + PRs | ✅ Done | Real check: demo retry → PR #1; pushed bug → webhook → PR #2 in ~50 s; both PRs pass GitHub CI |
| 5 | Frontend | ✅ Done | UI from the Claude Design wireframes; real journey (register → install → connect → failed CI → live → validated PR #4) in 43 s |
| 6 | Deployment + production readiness (AWS) | 📝 Planned (6A owner-only, 6B private beta), waiting for review | — |
| 7 | Hardening | ⬜ Not started | — |

**Current phase:** Phase 5 done; validation upgraded (test-failure diff, real check passed 2026-12-21). **Next:** Phase 6 on AWS, planned below in two stages (6A owner-only production, 6B private beta); waiting for the owner's review. Nothing is deployed or purchased until then.

## How we work

1. **Plan** the phase in this file (goal, scope, tasks, done-when) and get the owner's OK.
2. **Build** it test-first, one task at a time; tick tasks as they land.
3. **Verify** against the done-when list. Real runs that cost money (OpenAI) happen only with the owner's OK.
4. **Record** it: a docs.md entry, a Results section here, and new decisions in the [decisions log](#decisions-log).

Each phase below uses the same sections: **Goal · Scope · Tasks · Done when · Results**. Finished phases keep their design notes in a collapsed block.

---

## Phase 0 — Project structure ✅

**Goal:** a repo and dev stack that every later phase builds on.

**Tasks**
- [x] git repo, ignore/editor/env files, README
- [x] Django 5.2 backend with uv (Python 3.12), settings split by environment
- [x] Celery app with `agent` and `sandbox` queues
- [x] Docker Compose dev stack: postgres, redis, api, worker, sandbox-worker
- [x] Makefile, pre-commit, GitHub Actions CI
- [x] Health endpoint

**Results:** `make up` starts the stack; CI runs lint, types and tests on every push.

---

## Phase 1 — Backend foundation ✅

**Goal:** users, organizations and the data model, with tenant-isolated read APIs.

**Tasks**
- [x] PostgreSQL configuration (SQLite fallback for quick local tests)
- [x] Email-login custom User; register / login / logout / me / csrf with session auth, CSRF, login rate limit
- [x] Organization + OrganizationMember; personal org at signup; org-scoping helpers
- [x] Models: GitHubInstallation, Repository, Investigation, StatusChange, ProposedFix, PullRequest, AgentExecution
- [x] Status machine with persisted history, compare-and-set, 3-attempt limit
- [x] Read APIs: repositories, investigations (+ filters, detail, logs), pull requests, dashboard
- [x] Admin for all models
- [x] Tests: models, status machine, auth, API, tenant isolation, admin

**Results:** all APIs scoped to the user's organizations; cross-org access tests pass.

---

## Phase 2 — Agent ✅

**Goal:** the agent reliably diagnoses a *real* GitHub Actions failure and produces a sensible patch that applies cleanly.

**Scope**
- In:
  - the LangGraph workflow
  - GitHub API log and repo retrieval (pulled forward from Phase 4)
  - log analysis, root cause and patch generation with OpenAI
  - persistence into the existing models
  - Celery status tracking
  - tests for the whole workflow
- Out: running repo code (Phase 3), PRs, webhooks and the install flow (Phase 4), frontend.

**Tasks**
- [x] Redaction + log parser
- [x] Workspace + read-only tools + patching
- [x] GitHub client
- [x] LLM client + schemas + prompts
- [x] Nodes + recorder
- [x] Graph + checkpointer
- [x] Celery task + `investigate_run` management command
- [x] Whole-workflow tests
- [x] Eval fixtures + `make eval`
- [x] Real-run check on the demo repo
- [x] docs.md entry

**Done when**
- [x] All tests pass with no network
- [x] Eval: right error type and files for ≥ 80% of fixable cases; ≥ 70% give a patch that passes the rules and `git apply --check`; environment-only and injection cases are handled without following injected instructions. *Measured in Phase 3's eval: 8/8 diagnosis, 7/7 patches apply after the EOF fix.*
- [x] One real failure on the demo repo diagnosed correctly, visible through `/api/investigations/{id}/`

**Results:** `macl-p1/buildfix-demo` run 50607301957 was diagnosed as the half-even/half-up rounding bug in `src/invoicing/totals.py` (confidence 0.98), with a one-line patch. 6 OpenAI requests, about 9.2k input and 1.6k output tokens.

<details>
<summary>Design notes (flow, components, persistence, settings)</summary>

### How an investigation is started
There are no webhooks yet, so a management command creates the investigation and queues it:

```bash
python manage.py investigate_run --repo owner/name --run-id 123456789 --org 1
```

The command:
- looks up the App installation for the repo through the GitHub API
- creates or reuses `GitHubInstallation` and `Repository`
- creates the `Investigation`, or reuses it, since there's one per run
- queues `agent.run_investigation`

Phase 4's webhook calls the same service function.

### Flow and statuses

```
pending → fetching_logs  [fetch_failure_logs]          GitHub: run, failed jobs, job logs → redact → trim
        → analyzing      [analyze_logs]                LLM → ErrorAnalysis (errors, stack-trace files, failing tests)
                         [retrieve_repository_context] download tarball at commit SHA → safe extract →
                                                        LLM with read-only tools (list/read/search), bounded
                         [identify_root_cause]         LLM → RootCause {error_type, root_cause, affected_files,
                                                        explanation, confidence}
            ├─ confidence < BUILDFIX_MIN_CONFIDENCE or no evidence → unable_to_fix
        → generating_patch [generate_patch]            LLM → PatchProposal {patch (unified diff), explanation,
                                                        files_changed} → patch rules → `git apply --check`
            ├─ rejected / doesn't apply → retrying → generating_patch (feedback included; max 3 attempts)
            ├─ 3 attempts used → unable_to_fix
        → validating     (Phase 3 continues from here)
any unhandled error → failed (reason recorded)
```

### Components

| Where | What |
|---|---|
| `apps/github_integration/client.py` | GitHub App JWT (PyJWT, RS256) → installation token, cached in memory for about 50 minutes and never stored or logged. Thin `httpx` client with a host allowlist. Methods: `get_repo_installation`, `get_workflow_run`, `list_failed_jobs`, `download_job_log` (5 MB cap), `download_tarball` (100 MB cap). |
| `apps/agent_service/redact.py` | Masks tokens, keys, JWTs, private-key blocks, credential assignments and URL credentials before anything reaches the LLM, DB or app logs. |
| `apps/agent_service/log_parser.py` | Deterministic: strips timestamps/ANSI, finds the failed step and its command, error lines, tracebacks, file paths, pytest node IDs; keeps a bounded excerpt. |
| `apps/agent_service/workspace.py` | Temp workspace per investigation with safe tarball extraction. It rejects absolute paths, `..`, links and devices, and caps size and file count. It never executes anything. |
| `apps/agent_service/tools.py` | Read-only model tools: `list_files`, `read_file`, `search_code`. Paths are confined to the workspace, outputs are size-capped, and calls are capped at 15. |
| `apps/agent_service/patching.py` | Applies the patch rules (SPEC §3.5), then `git apply --check`. Before checking, it corrects hunk counts and trims phantom blank lines past the end of a file. |
| `apps/agent_service/llm/` | The `LLMClient` protocol. `OpenAIClient` uses the Responses API with Pydantic structured output and function tools, and handles incomplete or refused responses. `FakeLLMClient` is for tests. |
| `apps/agent_service/nodes/`, `graph.py` | One module per node, each wrapped by a recorder that writes `AgentExecution`. A LangGraph `StateGraph` with a Postgres checkpointer. |
| `apps/agent_service/tasks.py` | `agent.run_investigation`: idempotent, `acks_late`, resumes from the checkpoint. |
| `evals/fixtures/` + `make eval` | 8 seeded-failure repos with recorded CI logs; real OpenAI with fake GitHub. Paid, so it runs only with the owner's OK. |

### What gets persisted
- `Investigation`:
  - the redacted log excerpt
  - `error_type`, `root_cause`, `affected_files`, `explanation`, `confidence`
  - status and reason, `retry_count`, timestamps
- `ProposedFix` per attempt: patch, explanation, files, validation status.
- `AgentExecution` per node run; `StatusChange` per transition.

### Settings
`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `OPENAI_API_KEY`, `BUILDFIX_LLM_MODEL`, `BUILDFIX_LLM_REASONING_EFFORT`, `AGENT_MAX_TOOL_CALLS`, `AGENT_MAX_LOG_BYTES`, `AGENT_MAX_TARBALL_BYTES`, `AGENT_TIMEOUT_SECONDS`, `BUILDFIX_MAX_PATCH_ATTEMPTS`, `BUILDFIX_MIN_CONFIDENCE`. No new dependencies; `git` was added to the backend image.

</details>

---

## Phase 3 — Validation (sandbox) ✅

**Goal:** run the failing check with the agent's patch in an isolated Docker container. A patch counts as a fix only if the check passes there; failures feed the retry loop (3 attempts in total).

**Scope**
- In:
  - the sandbox image and executor
  - the baseline run, patch application, test run and retries
  - LangGraph pause/resume
  - `SandboxRun` records
  - the retry API and the stuck-investigation reaper
  - Compose and CI updates
- Out:
  - PR creation (Phase 4)
  - a dedicated sandbox host and gVisor (Phase 7)
  - an egress proxy (postponed by the lean spec)

**Tasks**
- [x] Runner image + `make sandbox-image`
- [x] Command allowlist + install detection
- [x] Executor (tested with a fake Docker client)
- [x] Docker integration and escape tests
- [x] `SandboxRun` model + sandbox task + shared workspace volume
- [x] Nodes (`apply_patch`, `validate_patch` with interrupt, `evaluate_validation`) + runner resume
- [x] Retry API + reaper + beat
- [x] Compose / CI updates
- [x] Whole-workflow tests
- [x] Real demo + paid eval with the sandbox (owner approved)
- [x] docs.md entry

**Done when**
- [x] All tests pass, including the Docker-marked ones in CI
- [x] The demo repo's patch is validated in the sandbox and the investigation shows it
- [x] A bad patch ends in `unable_to_fix` after 3 attempts, with each attempt's sandbox output stored. *Covered by whole-workflow tests, not by a real run.*
- [x] Every escape test is contained (network, filesystem, privileges, environment, PIDs, memory, timeout, disk)

**Results**
- **Demo:** the rounding fix passed in the sandbox. Without the patch, 1 test failed and 3 passed; with it, all 4 passed. 5 OpenAI requests.
- **Eval, first run:** diagnosis 8/8, 5 of 7 fixable cases validated. This exposed three bugs: phantom end-of-file lines in patches, the eval scoring context lines as unsafe, and plain `pytest` not seeing venv packages. All three are fixed, with tests.
- **Eval, rerun:** diagnosis 8/8, all safe, **6 of 7 validated**. The failing case, `missing_dependency`, failed because of the venv bug, which was fixed afterwards and confirmed in the sandbox; not yet re-measured with the model.
- **Tests:** 404 pass, including 10 real Docker tests.

<details>
<summary>Design notes (flow, sandbox, API, settings, security)</summary>

### Flow and statuses

```
… generating_patch [generate_patch]   rules + git apply --check
   → validating  [apply_patch]          copy the pristine workspace, plain `git apply`
                                         ├─ doesn't apply → retrying (counts as an attempt)
                 [validate_patch]       queue a sandbox job and pause the graph (LangGraph interrupt)
                     sandbox worker:     baseline run (attempt 1 only) + patched run → SandboxRun rows
                                         → re-queues agent.run_investigation, which resumes the graph
                 [evaluate_validation]  baseline passed     → unable_to_fix ("failure did not reproduce")
                                         install failed      → unable_to_fix
                                         patched run exit 0  → fix passed
                                         otherwise           → retrying with the test output as feedback
   fix passed → stays `validating`, fix marked `passed` (Phase 4 adds creating_pr → completed)
```

- **The agent doesn't wait on Docker.** `validate_patch` pauses the graph, and the agent task returns. The sandbox job stores its result and re-queues the agent, which resumes from the checkpoint.
- **Baseline run:** on attempt 1 the check also runs without the patch. If it already passes, the failure can't be reproduced, so the run stops as `unable_to_fix`.

### Sandbox

| Piece | What it does |
|---|---|
| `buildfix-sandbox:py3.12` | `python:3.12-slim` with pytest, ruff, flake8 and mypy, run as user 10001. Flattened so it inherits no environment variables. |
| Hand-off | The agent worker writes the patched workspace tar to the shared `workspaces` volume. The sandbox worker holds no GitHub or OpenAI credentials. |
| `executor.py` | One fresh container per run:<br>- uid 10001, read-only root, `cap_drop=ALL`, no-new-privileges<br>- 2 CPUs, 2 GB memory, 256 PIDs<br>- size-capped tmpfs for `/work`, `/deps` and `/tmp`; empty environment; no host mounts or socket<br><br>Install runs with network into `/deps/venv`. The network is then removed and that's verified, and the check runs under a timeout. Output is redacted, and the container is always removed. |
| `install.py` | `requirements*.txt` → `pip install -r`; otherwise `pyproject.toml`/`setup.py` → `pip install -e ".[test]"` or `-e .`. |
| `commands.py` | Uses the CI step's command only if it's an allowlisted pytest/ruff/flake8/mypy command with safe arguments, run as an argument list. Plain `pytest`/`flake8`/`mypy` run as `python -P -m <tool>` so they use the venv. Anything else falls back to `python -m pytest -q`. |
| `SandboxRun` | Kind (baseline/patched), commands, phase reached, exit code, timeout flag, duration, redacted output tail, junit summary. |

### API and housekeeping
- `POST /api/investigations/{id}/retry/`:
  - only from `failed` or `unable_to_fix`, and rate-limited
  - bumps `run_number`, so earlier attempts are kept
- **Stuck reaper** (celery beat, every 5 minutes): marks investigations with no progress for 30 minutes as `failed`.

### Settings
`SANDBOX_IMAGE`, `SANDBOX_RUNTIME`, `SANDBOX_NETWORK`, `SANDBOX_CPUS`, `SANDBOX_MEMORY`, `SANDBOX_PIDS`, `SANDBOX_WORK_SIZE`, `SANDBOX_DEPS_SIZE`, `SANDBOX_INSTALL_TIMEOUT`, `SANDBOX_TEST_TIMEOUT`, `SHARED_WORKSPACE_DIR`, `STUCK_INVESTIGATION_MINUTES`. No new Python dependencies.

### Security notes
- **The Docker socket is root on its host.** Only `sandbox-worker` mounts it. It holds no credentials, and nothing it launches gets the socket.
- The install phase has open internet, so install scripts can run arbitrary code inside the limited container. **Until Phase 7, run only repositories you trust.**
- On EC2 (Phase 6), block the instance metadata endpoint from containers.

</details>

### Upgrade: test-failure diff (2026-12-21) ✅
Validation used to decide on exit codes, so any repo with an unrelated failing test could never be fixed. Now it compares the baseline and patched runs test by test (SPEC §3.6):
- [x] Per-test results from a real XML parse of pytest's JUnit report (`-o junit_family=xunit1` for exact node IDs); `report_status` names missing/malformed/incomplete/ambiguous reports, which never count as an empty suite
- [x] `RootCause.target_tests`: the CI failing tests the diagnosis claims to fix (only ones CI reported)
- [x] Acceptance policy A–F in `agent_service/validation_policy.py`; new `passed_with_preexisting_failures` and `inconclusive` statuses; `ProposedFix.validation_report`
- [x] Isolated, offline re-run of new failures (≤ 10) to separate flaky tests from regressions
- [x] Patch rules: fewer assertions in a test file, and `collect_ignore` / `--deselect` / `--ignore` / collection hooks in pytest config, are rejected
- [x] PR body warns at the top and lists targets fixed, pre-existing failures, potentially flaky tests and CI failures not reproduced; the dashboard counts these PRs separately; the UI shows the test breakdown
- [x] Tests: 610 backend (plus 11 real-Docker), 42 frontend
- [x] Review fixes (2026-12-21), all with regression tests: pytest hooks/plugins/selection flags rejected in patches; tests that disappear are rejected; targets must be reproduced for every accepted status (module-level collection errors parsed); potentially flaky new failures are inconclusive (no PR); failure fingerprints catch pre-existing failures that change; honest PR/UI wording; reversible migration (tested on PostgreSQL 16); unmatched targets inconclusive; suffix matching needs one consistent offset; re-runs keep the CI config flags; partial fixes shown as such in every list; stale baselines re-run
- [x] Real check on GitHub with a repo that has an unrelated failing test. Run 1 FAIL (multi-file patches broke `git apply --check --recount`; fixed). **Run 2 PASS:** `passed_with_preexisting_failures`, [PR #5](https://github.com/macl-p1/buildfix-demo/pull/5) (see docs.md)

---

## Phase 4 — GitHub integration + PRs ✅

**Goal:** a failed workflow run on a connected repo starts an investigation automatically, and a validated fix becomes an open PR for human review.

**Scope**
- In:
  - the GitHub App install flow
  - listing, connecting and disconnecting repositories
  - the webhook receiver
  - PR creation, and the `creating_pr → completed` statuses
- Out: auto-merge (never), the frontend (Phase 5), production webhook hosting (Phase 6).

### Flow

```
Install:  GET /api/github/install/  → redirect to github.com/apps/<slug>/installations/new?state=<signed>
          GET /api/github/callback/?installation_id&code&state
              → check state (same user, < 1 h old)
              → exchange code for a one-time user token; GET /user/installations must list the id
              → link GitHubInstallation to the user's organization (owner/admin only)
Connect:  GET  /api/github/installations/                     the org's installations
          GET  /api/github/installations/{id}/repositories/   repos the App can see (GitHub API)
          POST /api/repositories/connect/  {installation, github_repository_id}   (owner/admin)
          DELETE /api/repositories/{id}/   soft disconnect (is_active = false)    (owner/admin)
Webhook:  POST /api/webhooks/github/
              → HMAC-SHA256 check (constant time), size cap → 401/413 on failure
              → WebhookDelivery(delivery_id unique): duplicate → 200, nothing else happens
              → workflow_run.completed with conclusion failure/timed_out on a connected, active repo,
                not a fork, not a buildfix/* branch, not our bot → queue agent.start_from_webhook → 202
              → installation deleted/suspend/unsuspend, installation_repositories removed → update rows
Agent:    … evaluate_validation (passed) → create_pull_request → finalize (completed)
```

### PR creation (`create_pull_request` node)
- Status `validating → creating_pr`, then `completed` with the PR URL, or `failed` with a readable reason, e.g. "the GitHub App lacks write permission".
- The commit goes through GitHub's Git Data API:
  1. Re-apply the validated patch to a fresh copy of the workspace.
  2. Build a tree on top of the failing commit's tree.
  3. Create a commit whose parent is the failing commit.
  4. Create the branch `buildfix/<id>-<short-sha>`, with `-r<n>` added on manual retries.

  Nothing is pushed with git, and no token touches disk. GitHub signs App commits.
- **Base branch:** the branch that failed. A PR is never merged, and never touches an existing branch.
- **Idempotent:**
  - There's one `PullRequest` per investigation.
  - If the branch already exists, it's reused only if its commit has our exact tree and parent; otherwise the run fails.
  - An existing open PR for the branch is reused.
- **PR body:** the failure summary, root cause, explanation, the diff, and sandbox results (before and after the patch).
  - Model-written text is redacted.
  - `@` mentions are neutralized so the model can't ping people.
  - The body is capped below GitHub's limit.

### Data and settings
- **New model** `WebhookDelivery`: delivery_id (unique), event, action, outcome, received_at.
- **Settings already in `.env`** from the App's creation: `GITHUB_APP_SLUG`, `GITHUB_WEBHOOK_SECRET`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`.
- **Host allowlist:** `github.com` is added for the OAuth code exchange only.
- **Throttle:** a `webhook` rate scope.

**Tasks**
- [x] GitHub client: installation repositories, user installations (OAuth), Git Data + pulls write calls
- [x] Install flow: `install` / `callback` endpoints with signed state and OAuth check
- [x] Installations + repository listing, `connect`, `DELETE` (owner/admin)
- [x] Webhook receiver: HMAC, size cap, delivery dedupe, guards, 202; installation events
- [x] `start_from_webhook` task sharing `start_investigation`'s logic
- [x] `create_pull_request` node, graph edges, `completed`; runner and reaper no longer treat "validating + passed" as done
- [x] Eval harness: fake PR creation, scored as `completed`
- [x] SPEC / README / `.env.example` / docs.md
- [x] **Owner, on GitHub:** add write permissions (Contents, Pull requests), subscribe to events, set the webhook URL and callback URL, turn on "Request user authorization (OAuth) during installation"
- [x] Real check (owner's OK): demo failure → validated fix → PR opened on `buildfix-demo`; then a pushed broken commit → webhook → PR

**Done when**
- [x] Webhook tests:
  - a tampered or missing signature gets 401
  - a duplicate delivery does nothing
  - forks, `buildfix/*` branches and bot runs are ignored
  - one run makes one investigation
- [x] Install callback tests: a wrong user, an old or forged state, or an installation the user can't access is rejected
- [x] Cross-org tests for connect, disconnect and installation listing
- [x] The PR node creates the branch and PR through mocked GitHub; a re-run doesn't create a second PR, and a crash after the branch is created resumes and reuses it
- [x] On the real demo repo: one open PR with the validated fix, never merged

**Results**
- **Step 1** (retry of the demo failure, run 3): `completed` in about 30 s → [PR #1](https://github.com/macl-p1/buildfix-demo/pull/1), `buildfix/3-e96cb04-r3` → `main`. It's a one-line rounding fix in a GitHub-verified bot commit whose parent is the failing commit. Sandbox: 1 failed before the fix, 4 passed after.
- **Step 2** (pushed `demo/webhook-check` with a seeded `price + qty` bug): CI failed, and the webhook travelled through smee.io and the forwarder to the API. It was queued, and the investigation went `fetching_logs → … → completed` → [PR #2](https://github.com/macl-p1/buildfix-demo/pull/2) against `demo/webhook-check`, about 50 s after the push. Sandbox: 4 failed before the fix, 4 passed after.
- GitHub's own CI passed on both PR branches. Of the 9 `workflow_run` deliveries, 1 was queued and 8 were ignored as designed (`requested`, `in_progress`, or a successful run). Nothing was merged.

---

## Phase 5 — Frontend ✅

**Goal:** a web UI where a developer signs in, connects repositories, and watches investigations move from failure to PR. It covers the four pages in SPEC §3.8.

**Scope**
- In:
  - Next.js app with the pages below
  - typed API client generated from `backend/openapi.yaml`
  - session auth with CSRF; polling for status
  - a `frontend` service in Docker Compose
  - tests and a CI job
  - small backend changes the UI needs
- Out:
  - WebSockets (polling only, per the spec)
  - a separate pull-requests page (PR links live on investigations)
  - org management UI (invites, roles)
  - production build and hosting (Phase 6)

### Architecture

```
Browser ──► Next.js (localhost:3000)
              ├─ pages (React, client-side data fetching)
              └─ rewrite /api/*  ──►  Django api:8000/api/*      (same origin for the browser)
```

- **Same origin through a proxy.** Next.js forwards `/api/*` to Django, so the browser sees one origin.
  - The session cookie and `csrftoken` work as they are: no CORS, and no tokens in JavaScript storage.
  - Django needs `CSRF_TRUSTED_ORIGINS=http://localhost:3000` in dev, because the proxied request's `Origin` is the frontend.
- **Data:**
  - `openapi-typescript` generates types from `backend/openapi.yaml`, and `openapi-fetch` gives a typed client. CI fails if the generated types are stale.
  - TanStack Query handles caching and polling. A list refreshes every 10 s; an investigation refreshes every 3 s until it reaches a final status, then stops.
- **Auth:**
  - On load, the app calls `GET /api/auth/csrf/` and `GET /api/auth/me/`. A 401 or 403 sends the user to `/login?next=…`, and `next` must be a relative path, so it can't redirect to another site.
  - Unsafe requests send `X-CSRFToken` from the `csrftoken` cookie.
  - Owner/admin-only buttons (install, connect, disconnect) show by `role` from `/me`; the API enforces them anyway.
- **Install flow:** the "Install GitHub App" button is a plain link to `/api/github/install/?organization=<id>`. After GitHub, the callback **redirects** to `FRONTEND_URL/settings?github=installed` (or `?github_error=<reason>`) instead of returning JSON. The App's callback URL doesn't change.

### Pages

| Route | Shows | API |
|---|---|---|
| `/login`, `/register` | email and password forms | `auth/csrf`, `auth/login`, `auth/register` |
| `/` Dashboard | tiles (connected repos, total, successful fixes, failed, in progress); recent investigations with status badges; connected repos | `dashboard`, `investigations?page_size=10`, `repositories` |
| `/repositories` | connected repos; link to Settings to connect more | `repositories` |
| `/repositories/[id]` | name (link to GitHub), default branch; investigation history with a status filter; Disconnect (admins) | `repositories/{id}`, `investigations?repository=` |
| `/investigations/[id]` | header (repo, workflow, branch, short SHA, link to the Actions run), live status and timeline; root cause card; one tab per attempt with the diff, explanation, and before/after sandbox results; agent steps; collapsible failure log; PR card; Retry when `failed` or `unable_to_fix` | `investigations/{id}`, `/{id}/logs`, `/{id}/retry` |
| `/settings` | Account: name, organizations and roles. GitHub: installations, Install App, and each installation's repos with Connect/Disconnect | `auth/me`, `github/installations`, `/{id}/repositories`, `repositories/connect`, `repositories/{id}` DELETE |

**Shared components:** app shell with navigation and sign-out, `StatusBadge` (colour plus text label), `DiffView` (unified diff with line colours, written by hand: no dependency), `LogBlock` (monospace, collapsible, scrolls), `Stat`, empty, loading and error states.

### Security rules for the UI
- Everything from repos, logs and the model is rendered as **plain text**: no `dangerouslySetInnerHTML`, and no Markdown rendering of model output.
- External links only to `https://github.com/…` (checked), with `rel="noopener noreferrer"`.
- Security headers from Next config: CSP (`default-src 'self'`), `frame-ancestors 'none'`, `Referrer-Policy`, `X-Content-Type-Options`.
- No secrets in frontend env vars; the only one is the proxy target (`API_ORIGIN`).

### End-to-end test: the real user journey

The final E2E walks the whole product the way a user does, not just "login renders":

> **Register → Install GitHub App → Connect repository → Trigger a failed workflow → Watch the investigation → See the validated PR**

It runs in two forms:

**A. Automated (`make e2e`, and in CI on every push).** Playwright drives the real UI, which talks to the real API, Celery workers, Postgres, Redis and **the real Docker sandbox**. Only the two outside services are replaced, because CI can't sign in to GitHub or approve an install, and shouldn't spend OpenAI money on every push:

- **GitHub stub** (`e2e/github_stub/`, Python standard library) plays both github.com and api.github.com:
  - the install page, with an **Install** button that redirects back to our callback with `installation_id`, `code` and `state`, like GitHub does
  - the OAuth code exchange and `/user/installations`
  - installation tokens and the installation's repositories
  - the workflow run, its jobs and its log
  - the repository tarball (the demo repo with its seeded bug)
  - Git Data and pull requests, which it records
  - a control endpoint, `POST /_stub/trigger-failed-run`, that sends a **signed** `workflow_run` webhook to `/api/webhooks/github/`, exactly as GitHub would after a failed push
- **Scripted LLM** (`BUILDFIX_LLM_PROVIDER=scripted`): replays recorded model answers for the demo bug, the same answers a real run produced. The agent still runs every real step: log parsing, workspace, patch rules, `git apply`, sandbox baseline and patched runs, PR body and Git Data calls.

Journey steps and what each asserts:

| Step | User action (Playwright) | Assert |
|---|---|---|
| 1. Register | fill `/register`, submit | lands on the dashboard, signed in, with zero repos |
| 2. Install | Settings → **Install GitHub App** → stub install page → **Install** | back on Settings with "installed"; the installation is listed |
| 3. Connect | pick `acme/buildfix-demo` → **Connect** | shows as connected; appears on Repositories and the dashboard |
| 4. Trigger | test calls the stub's trigger, standing in for "push a broken commit" | the webhook returns 202; a new investigation appears on the dashboard within seconds, without a reload (polling) |
| 5. Watch | open the investigation | the status badge moves through at least `analyzing` and `validating` to `completed` **without a reload**; the timeline lists each status; polling stops at the final status |
| 6. Validated PR | — | root cause card (the demo's real error type); the diff shows the one-line fix; sandbox **before: failed, after: passed** with test counts; PR card links to the stub's PR; the stub recorded exactly one PR on a `buildfix/` branch, against the failing branch, never merged |

Guard rails for the stand-ins:
- The stub's URLs and the scripted LLM are accepted **only** by a dedicated `config.settings.e2e` module. In `dev` and `prod` settings, GitHub URLs must be the real ones, and `scripted` is refused at startup.
- Neither stand-in lives in the production code path: the stub is a separate container, and the scripted LLM is an `LLMClient` like the test fake.

**B. Real run, once, with you present.** The same journey against real GitHub and OpenAI, using the Browser pane:
1. A fresh user registers at `localhost:3000`.
2. They click **Install GitHub App**; you sign in on github.com and approve, which only you can do.
3. They connect `buildfix-demo`.
4. I push a broken commit to a new branch (with your OK).
5. We watch the investigation page update live until the real PR appears.

Evidence (screens, the PR link) goes in docs.md. It costs a few OpenAI calls and writes to `buildfix-demo`, so it runs only with your OK.

Before B: the App's installation is currently linked to the old dev organization, so a fresh user would get "linked to another organization". The dev link is removed first. That's local dev data only, and I'll ask before deleting it.

### Backend changes (small)
- `GET /api/github/callback/` redirects to `FRONTEND_URL` with the result. JSON stays available with `?format=json` for scripts and tests.
- New setting `FRONTEND_URL`; dev adds `http://localhost:3000` to `CSRF_TRUSTED_ORIGINS`.
- Regenerate `openapi.yaml` and check its `operationId`s and enums are stable for codegen.
- **For the E2E only:**
  - `GITHUB_API_URL` and `GITHUB_WEB_URL` settings, with the real hosts as defaults. Only `config.settings.e2e` may change them, and the host allowlist follows them.
  - A `scripted` `LLMClient` that reads recorded answers, allowed only in that same settings module. Tests check that `dev` and `prod` refuse both.
  - The UI's "GitHub link" origin comes from config (default `https://github.com`), so stub PR links render in the E2E.

### Dependencies (new, all frontend)
- `next`, `react`, `react-dom`, `tailwindcss`: the stack chosen in SPEC.
- `@tanstack/react-query`: polling, caching, refetch after actions.
- `openapi-typescript` (dev) + `openapi-fetch`: typed API without hand-written types.
- `vitest`, `@testing-library/react`, `jsdom` (dev): unit and component tests.
- `@playwright/test` (dev): the end-to-end journey, run in the official Playwright Docker image.
- Node isn't installed on this machine, so everything runs in a `node:22-alpine` container (Compose service and `make` targets). **Pulling the images and npm packages is a download; it starts only after your OK.**

### Tasks
- [x] Scaffold `frontend/` (Next.js App Router, TypeScript strict, Tailwind, ESLint), `frontend` Compose service, `make fe-install / fe-lint / fe-test / fe-types / fe-build` (dev server runs in `make up`; `fe-e2e` comes with the E2E task)
- [x] API layer: generated types, `openapi-fetch` client with CSRF, Query client, auth context with redirect guard
- [x] Backend: callback redirect, `FRONTEND_URL`, `CSRF_TRUSTED_ORIGINS` (with tests)
- [x] App shell + login/register
- [x] Dashboard
- [x] Repositories list + detail
- [x] Investigation detail (status polling, timeline, root cause, attempts with `DiffView` and sandbox results, agent steps, logs, PR card, retry)
- [x] Settings (account, installations, install button, connect/disconnect)
- [x] Component tests (Vitest)
- [ ] ➜ moved to Phase 6 (task 6.9). E2E stand-ins: GitHub stub container, scripted LLM recorded from a real demo run, `config.settings.e2e`, configurable GitHub URLs with guards (+ backend tests that `dev`/`prod` refuse them)
- [ ] ➜ moved to Phase 6 (task 6.9). E2E journey (Playwright): Register → Install → Connect → Trigger failed run → Watch live → Validated PR; plus a short retry test (a scripted bad patch ends `unable_to_fix`, **Retry** in the UI starts a new run)
- [ ] ➜ moved to Phase 6 (task 6.9). CI `frontend` job: lint, typecheck, unit tests, build, generated types up to date. CI `e2e` job: builds the sandbox image, brings up the Compose stack with the `e2e` profile, and runs the journey
- [x] Real run B with the owner (paid; writes to `buildfix-demo`); results in docs.md
- [x] README, CLAUDE.md commands, SPEC, docs.md

### Done when
- [x] `make up` serves the UI at `http://localhost:3000`, and every API call goes through the proxy (same origin)
- [ ] ➜ moved to Phase 6. **Automated journey (A) passes locally and in CI:** Register → Install GitHub App → Connect repository → Trigger failed workflow → Watch investigation (live, no reloads) → See validated PR (before failed, after passed, one PR on a `buildfix/` branch, not merged)
- [x] **Real journey (B) done once with the owner** against real GitHub and OpenAI, ending in a real PR on `buildfix-demo`
- [x] An investigation page updates live while the agent runs, then stops polling at a final status, and shows root cause, diff, sandbox before/after, agent steps, logs and the PR link
- [x] Connect works for admins (real run); all three are locked for developers (checked in the browser). Retry and Disconnect from the UI are covered by the automated journey (moved to Phase 6), not yet clicked against a live run
- [x] Tests (Vitest, plus the redirect checked in the browser):
  - signed-out users are redirected
  - an external `next` is ignored
  - model or log text containing HTML or `<script>` shows as text
  - a non-GitHub link isn't rendered as a link
  - CSRF header is sent on unsafe requests
- [x] Lint, typecheck, unit tests and build pass locally (CI job moved to Phase 6)

---

## Security hardening before the beta (audit 2026-12-21) ✅ (code; infra items stay in Phase 6)

From the security audit's P0/P1 list. Each item has regression tests; see docs.md for detail.

- [x] **C1** Install-phase network: `internal` sandbox network + PyPI-only CONNECT proxy (`sandbox-images/egress-proxy`); executor fails closed (network missing/not internal, proxy unset/unreachable). Docker escape test from an install-phase container: host ports, other networks/containers, metadata, private ranges, internet and DNS blocked; proxy refuses all but PyPI:443.
- [x] **C1** Dev stack: Postgres/Redis not published, API/UI on 127.0.0.1, Redis password, generated secrets (`make env`); compose refuses to start without them.
- [x] **C2 (code part)** `SANDBOX_REQUIRED_RUNTIME` guard (prod default `runsc`); sandbox worker's own DB role (SELECT + result-column UPDATE on sandbox runs) and its own Django secret key. *The dedicated gVisor host stays task 6.3.*
- [x] **H1** Invite-only registration; `GITHUB_ALLOWED_ACCOUNTS` at install, listing/connect, webhook, start, retry, agent start.
- [x] **H2** Trusted client IP for throttles; per-email login lockout.
- [x] **H3** Pause switch, one active investigation per repository (DB constraint), daily per-org run cap, at creation and retry with the org row locked.
- [x] **M1** Installation tokens scoped to one repository + needed permissions.
- [x] **M2** Admin off unless `DJANGO_ADMIN_ENABLED`; production settings refuse unsafe values at startup.
- [x] **L1** Patches: no symlinks, submodules, executable files or mode changes.
- [ ] Later (not P0/P1): `/api/schema/` behind login (L2), streamed non-redirect downloads (L3), webhook-delivery retention (L4), image digests + pytest bump (L5), shorter sessions (L6).

## Feature: bring your own OpenAI key ✅ (2026-12-21)

Owner's decisions: a key is **individual or organization-scoped, chosen by the user**; a failing chosen key **fails the run clearly, never falls back**; invariant 2 amended to allow encrypted storage only (SPEC §3.7a).

- [x] `apps/llm_keys`: `LLMKey` (one per organization / per user, ciphertext only), AES-256-GCM bound to the owner, `BYOK_ENCRYPTION_KEY` (generated by `make env`; required in production)
- [x] API `/api/llm-keys/`: list, save (checked with OpenAI first), delete, re-check; org keys owners/admins only; throttled; never returns a key
- [x] Agent: key per run (individual of the retrying user → organization → BuildFix), source recorded on the investigation, clear failure + key marked on 401/403/quota, no fallback; retries record `started_by`
- [x] Frontend: Settings "OpenAI API key" card; "Paid with …" on the investigation page
- [ ] Production: put `BYOK_ENCRYPTION_KEY` in Secrets Manager (S8); key rotation for it (re-encrypt rows) is not built yet

## Field test on public repositories 📝 (planned, before Phase 6 deploys)

Forked public Python projects, 15 failure scenarios in six batches, a scorecard, and targets to reach before going to AWS (zero sandbox escapes, zero wrong PRs). Details: [field-test-plan.md](field-test-plan.md).

## Phase 6 — Deployment and production readiness on AWS 📝 (planned; waiting for the owner's review)

**Goal:** BuildFix running on AWS behind HTTPS, first for the owner's own repositories (stage 6A), then for a small invited private beta (stage 6B). Backups must have been restored, alarms must have fired in a test, rollbacks must have been rehearsed, and spend must have a hard ceiling.

**How this phase is split**
- **Stage 6A, owner-only production.** Everything is deployed on AWS, but only repositories the owner controls run (invariant 9). Tasks 6.1–6.11 and 6.13.
- **Gate B, the beta security gate.** Other people's code runs only after: the dedicated sandbox host and gVisor are in place (6.3), install-phase egress is restricted (6.3, D9), the tenant-isolation audit passes (6.6), and a written security review is done (6.12).
- **Stage 6B, private beta.** Invited users and their own repositories (6.12).

**Not done until the owner says so:** creating AWS resources, buying a domain, any spend, creating or changing the production GitHub App, and inviting anyone. Everything that can be is built and tested locally first.

**Out of scope** (Phase 7 or later): Kubernetes, ECS/Fargate, Auto Scaling, Multi-AZ application hosts, microservices, per-job microVMs, Docker socket proxy, X-Ray / OpenTelemetry tracing.

### Target architecture (AWS)

```
               Route 53 (DNS, health check)        ACM certificate
                         │                               │
Internet ──► AWS WAF ──► Application Load Balancer :443 (HTTP→HTTPS redirect)
                         ├─ /api/*, /admin/ ──► app host :8000 (api)
                         └─ everything else ──► app host :3000 (web)

VPC, 2 AZs · public subnets: ALB + the two hosts (outbound via Internet Gateway, no NAT)
             private subnets: RDS + ElastiCache (no internet route)
┌─ App host · EC2 t3.medium · Compose ─────────┐   ┌─ Sandbox host · EC2 t3.large · Compose ───────┐
│ api      Django + gunicorn                    │   │ sandbox-runner  pulls the job API (HTTPS)       │
│ web      Next.js (next start)                 │   │ dockerd + gVisor (runsc) runner containers      │
│ worker   Celery "agent" queue                 │   │ egress proxy (PyPI allowlist, D9) for installs  │
│ beat     Celery beat (single instance)        │   │ SG inbound: none · no SSH (SSM only)            │
│ SG inbound: 8000/3000 from the ALB only       │   │ secrets: Redis AUTH only (no DB, D8)            │
│ secrets: Django, OpenAI, GitHub App, DB, Redis│   │ IAM: S3 hand-off read/delete, ECR pull, logs    │
└───────────────┬───────────────────────────────┘   └───────────────┬────────────────────────────────┘
                │ TLS                                                │ TLS
     RDS PostgreSQL 16 (encrypted, PITR)    ElastiCache Redis/Valkey (TLS + AUTH, encrypted)

S3: sandbox hand-off (workspace tarballs, 1-day expiry) · exports · ALB access logs   ECR (scan on push)
Secrets Manager + SSM Parameter Store (KMS) · CloudWatch Logs/metrics/alarms → SNS · CloudTrail
GuardDuty · AWS Backup · AWS Budgets      GitHub Actions ──OIDC──► ECR push, deploy via SSM Run Command
```

Why this shape:
- **Managed data services:** RDS gives automated backups and point-in-time recovery; ElastiCache gives TLS, AUTH and patching. Neither is ours to operate.
- **Two hosts, not one.** Repository code runs on a machine that holds **no** GitHub App key, OpenAI key or database password. A sandbox escape then reaches only the sandbox host. On the single-host plan it reached everything, including write access to every installed repository. This was Phase 7 before; it moves into Phase 6 because a private beta means running other people's code.
- **ALB + ACM + WAF** instead of Caddy on the host: managed certificates, health checks for deploys and rollbacks, and rate-limit rules in front of the webhook and auth endpoints.
- **EC2 + Docker Compose stays the unit of deployment.** The sandbox needs its own Docker daemon (with gVisor), which rules out Fargate, and Compose is what already works.
- **No NAT gateway** (D3): hosts sit in public subnets with no inbound rules except the ALB, so outbound traffic needs no NAT. Data stays in private subnets.
- **Cost:** see the rough estimate under the decisions table. Check it with the AWS Pricing Calculator for the chosen region before approving.

### Main risk, stated plainly: running repository code

The sandbox runs the repository's tests, `conftest.py` and `setup.py` (during `pip install`). Containers share their host's kernel.

| Risk | Impact | Phase 6 mitigation | What remains |
|---|---|---|---|
| Container escape (kernel/runtime bug) | Root on the **sandbox host** | gVisor `runsc`; uid 10001, read-only root, `cap_drop=ALL`, no-new-privileges, CPU/memory/PID/tmpfs/time limits (existing); dedicated host with no app secrets (6.3) | An escape still gives the Docker socket and Redis access on that host, so it can forge sandbox results (PRs still need human review) or disrupt queues. Phase 7: per-job microVMs |
| Forged sandbox results from a compromised sandbox host | Bad patches proposed as PRs in any tenant's repo | Results go back through the agent queue only (D8), checked against the job (`SandboxRun` row, run/attempt IDs); the agent re-checks the patch rules; PRs are never merged automatically | Can't be fully prevented while one host serves every tenant |
| Instance metadata | Instance-role credentials | IMDSv2, hop limit 1; `DOCKER-USER` drop to 169.254.169.254; a sandbox-host role that can only read/delete S3 hand-off objects, pull ECR and write logs | — |
| Exfiltration during `pip install` | Leaks the repository's own code; attack traffic leaves from our IP | Install-phase egress through an allowlist proxy (PyPI and files.pythonhosted.org only, D9); no secrets in containers (existing env tests) | Malicious packages that *are* on PyPI |
| Reaching internal services | Redis or the database from runner containers | Runner containers sit on a bridge with `DOCKER-USER` rules: no host, no VPC/RFC 1918, no link-local; the sandbox host has no database credentials at all (D8) | — |
| Abuse and cost | OpenAI and AWS spend, compute | Registration closed (6A) / invite-only (6B); installation-account allowlist; per-org daily caps; OpenAI hard limit; AWS Budgets; WAF rate limits | — |
| Resource exhaustion | Sandbox host unavailable | Existing per-container limits; concurrency 1; cgroup ceiling; auto-recovery alarm | Queue delays under load |

### Tasks
Each task lists its **objective**, **steps**, **acceptance criteria**, **security risks** and **dependencies**. Local work comes first; AWS work only after the owner's go-ahead.

#### 6.1 Production architecture and infrastructure as code
- **Objective:** All AWS resources defined in code, reviewable and reproducible, created in one stack.
- **Steps:**
  1. `infra/aws/` with CloudFormation templates (D2): network (VPC, 2 public + 2 private subnets, IGW, route tables, no NAT), security groups, ALB + target groups + listeners, ACM certificate (DNS validation in Route 53), WAF web ACL, two EC2 hosts (launch templates, IMDSv2 required, encrypted gp3, instance profiles), RDS, ElastiCache, S3 buckets, ECR repositories, KMS key, CloudWatch log groups, SNS topic, alarms, budgets, AWS Backup plan, CloudTrail, GuardDuty.
  2. Security groups: ALB 443/80 from the internet; app host 8000/3000 from the ALB SG only; sandbox host no inbound; RDS 5432 from the app host SG only; ElastiCache 6379 from the app and sandbox host SGs only.
  3. Host bootstrap (`infra/host/`): cloud-init plus an idempotent `setup.sh` for Ubuntu 24.04, Docker Engine + Compose, the SSM agent, the CloudWatch agent and unattended security upgrades, plus the `runsc` runtime on the sandbox host.
  4. `cfn-lint` and `cfn-guard`-style checks in CI. A change set is always reviewed before it is executed.
- **Acceptance:**
  - The stack creates from scratch in an empty account and region and deletes cleanly (except retained data).
  - Only 80/443 are reachable from the internet; no SSH anywhere; hosts are reachable by SSM Session Manager.
  - CI lints the templates.
- **Security risks:**
  - An over-broad security group or IAM policy in a template.
  - Public RDS or ElastiCache by mistake.
  - S3 buckets without Block Public Access.
  - Mitigated by template checks, explicit `PubliclyAccessible: false`, and a reviewed change set.
- **Dependencies:** D1–D7; the owner's AWS account and go-ahead; a domain (D1).

#### 6.2 PostgreSQL, Redis and Celery in production
- **Objective:** Managed, encrypted data services and a Celery setup that survives restarts, redeliveries and deploys.
- **Steps:**
  1. **RDS PostgreSQL 16** (D4): `db.t4g.small`, Single-AZ, gp3, storage encrypted with the KMS key, automated backups (14 days) and PITR, deletion protection, Performance Insights, `rds.force_ssl=1`, `statement_timeout` and `idle_in_transaction_session_timeout` in the parameter group.
  2. **Database roles:** `buildfix_migrate` (DDL, used only by the migrate job), `buildfix_app` (DML on app tables, no DDL), and a read-only `buildfix_metrics`. No app process uses the master user. Credentials in Secrets Manager with rotation.
  3. **Connections:** size `CONN_MAX_AGE` and gunicorn/Celery concurrency against `max_connections`; `sslmode=verify-full` with the RDS CA bundle.
  4. **ElastiCache** (D5), Redis-compatible: `cache.t4g.micro`, in-transit TLS, AUTH token, encryption at rest; no backups needed (queue state is rebuilt by the reaper, see 6.10).
  5. **Celery:**
     - `rediss://` broker with certificate checks;
     - `broker_transport_options.visibility_timeout` above the longest task;
     - `task_acks_late` and `worker_prefetch_multiplier=1`;
     - `task_ignore_result=True` and no result backend (results aren't read);
     - `worker_max_tasks_per_child`;
     - queues `agent` (app host) and `sandbox` (sandbox host);
     - exactly one `beat`.
  6. Verify that every task stays idempotent under redelivery (existing claim logic for sandbox runs; investigation locks).
- **Acceptance:**
  - Killing a worker mid-task leads to a redelivery that completes without duplicates.
  - The app works with TLS-only connections to both services.
  - Restoring a PITR copy works (see 6.10).
  - The migrate role is the only one with DDL rights (test).
- **Security risks:**
  - Plaintext connections inside the VPC.
  - The app using the master user.
  - Celery executing unexpected task types: JSON serializer only (already), and the sandbox host can publish only to the queues it needs (Redis ACL user per host).
- **Dependencies:** 6.1, 6.5.

#### 6.3 Secure sandbox isolation
- **Objective:** Repository code runs on a dedicated host that holds no application secrets, under gVisor, with no route to metadata or internal services and restricted egress during installs.
- **Steps:**
  1. **Sandbox host** (from 6.1) runs only `sandbox-runner` (S4/S5; it replaced the Celery `sandbox-worker`), `dockerd` with `runsc` as the sandbox runtime (`SANDBOX_RUNTIME=runsc`), and the runner image pulled from ECR.
  2. **Hand-off through S3 instead of a shared volume:** the agent uploads the workspace tarball to `s3://<handoff>/inv-<id>/run-<n>/<label>.tar` (SSE-KMS, 1-day lifecycle). The sandbox host's role can only `GetObject`/`DeleteObject` there. TDD in `sandbox_service/services.py` (a storage interface; the local volume stays for dev).
  3. **Results without database access** (D8): the sandbox task sends its result (status, exit code, output tail, per-test results, re-run) as a message on the `agent` queue. A small agent-side task validates it against the queued `SandboxRun` (same investigation/run/attempt/kind, status `running`), saves it, and resumes the investigation. TDD with forged and replayed results.
  4. **Network:** IMDSv2 hop limit 1, plus `DOCKER-USER` rules on the runner bridge (drop host, VPC CIDR, RFC 1918, link-local, metadata).
  5. **Install-phase egress through a small allowlist proxy on the host** (D9). It allows only `pypi.org` and `files.pythonhosted.org`; `pip` is pointed at it; all other egress from the runner bridge is dropped.
  6. **Docker containment tests on the sandbox host under `runsc`:**
     - all existing escape tests;
     - IMDS unreachable;
     - the VPC, RDS and ElastiCache unreachable from runner containers;
     - non-allowlisted domains unreachable during install;
     - runtime reported as `runsc`.
  7. A cgroup slice caps total sandbox CPU/memory; concurrency 1 (more later by measurement).
- **Acceptance:**
  - All containment tests pass on the real sandbox host.
  - The sandbox host's environment and instance role contain no OpenAI, GitHub, Django or database secrets (automated check against the rendered env and IAM policy).
  - A forged or replayed result message is rejected (tests).
  - A real investigation validates end to end through S3 hand-off and queue results.
- **Security risks:**
  - The Docker socket is root on the sandbox host; with no secrets there, the damage is limited to that host.
  - Forged results (table above).
  - gVisor compatibility gaps make some test suites fail (they become `inconclusive`, never a false pass).
  - Malicious PyPI packages.
- **Dependencies:** 6.1, 6.2, 6.5; D7, D8, D9.
- **Progress** (detailed plan: `phase-6.3-plan.md`, which replaces steps 2–3 above with a pull-based job API):
  - [x] S0 gVisor spike, and fixes F1–F3 (2026-12-21)
  - [x] S1 job API: runner keys, claim/heartbeat, leases, SKIP LOCKED, baseline-first ordering, app-side `known_failures` (2026-12-21)
  - [x] S2 result validation + resume: strict schema, lease checks, re-redaction, resume once per attempt (2026-12-21)
  - [x] S3 storage hand-off: signed URLs (local) / version-pinned presigned GETs (S3), verified runner download (2026-12-21)
  - [x] S4 sandbox-runner: standalone process, env allowlist, heartbeat/retry/backoff, startup sweep, verified downloads (2026-12-21)
  - [x] S5 dev cut-over: Compose runs sandbox-runner; Celery `sandbox` queue, `sandbox-worker` and its DB role retired (2026-12-21)
  - [x] S7 host bootstrap, local half: `infra/host/sandbox/setup.sh`, firewall, slice, sweep, runner unit, `infra/docker-compose.sandbox.yml`, `make sandbox-host-check` suite (2026-12-21); running it on the real host is part of S9
  - [ ] S8–S9 AWS infrastructure, real-host acceptance

#### 6.4 GitHub App and webhook security
- **Objective:** A production GitHub App with least privilege, webhooks that can't be forged, replayed or used to flood us, and installations limited to accounts we allow.
- **Steps:**
  1. Create a **separate** production App (the owner does this; I prepare the values). Webhook `https://<domain>/api/webhooks/github/`, callback `https://<domain>/api/github/callback/`, OAuth during install. Permissions: Actions read, Contents read & write, Pull requests read & write, Metadata read; events `workflow_run`, `installation`, `installation_repositories`. Private in 6A; public with an account allowlist in 6B (D12).
  2. `BUILDFIX_ALLOWED_GITHUB_ACCOUNTS`: the install callback and webhooks refuse installations from other accounts, with a clear message. Prod refuses to start with it empty. TDD.
  3. Keep the existing safeguards and add tests for the prod settings:
     - HMAC-SHA256 signatures with constant-time comparison;
     - idempotency by `X-GitHub-Delivery`;
     - one investigation per run;
     - bot branches ignored.

     Add a request body size limit at the WAF and in Django.
  4. WAF on the ALB: a rate-based rule on `/api/webhooks/github/`, an optional source-IP rule from GitHub's published `hooks` ranges (`/meta`), AWS managed common rules, and auth endpoint rate limits.
  5. App private key in Secrets Manager. Runbook for key rotation (GitHub allows two keys at once) and webhook secret rotation.
  6. Installation tokens stay in memory only (existing). Confirm with a log and database scan.
- **Acceptance:**
  - Unsigned, wrongly signed, replayed and oversized webhooks are rejected (tests, plus one manual check against prod).
  - An installation from an unlisted account is refused.
  - Key rotation is rehearsed once.
- **Security risks:**
  - App private key theft means write access to every installed repository; it lives only in Secrets Manager and on the app host, never on the sandbox host.
  - Webhook flooding → WAF and throttles.
  - Over-broad App permissions.
- **Dependencies:** 6.1 (domain, ALB, WAF), 6.5.

#### 6.5 Secret management
- **Objective:** Every secret lives in AWS, is encrypted with our KMS key, reaches only the process that needs it, and can be rotated by a runbook.
- **Steps:**
  1. **Secrets Manager:** RDS credentials (managed rotation), GitHub App private key, OpenAI key, Django secret key, webhook secret, OAuth client secret, Redis AUTH tokens (one per host). **SSM Parameter Store** (standard) for non-secret config.
  2. `scripts/render-env.sh` on each host fetches only that host's secrets (IAM scoped by name prefix) and writes per-service env files (root-owned, 0600) at boot and deploy. A CI check on the rendered files proves the sandbox host gets none of the app secrets.
  3. Nothing secret in images, Compose files, CloudFormation outputs, GitHub Actions logs or CloudWatch Logs (existing redaction, plus a CI grep on built images).
  4. Runbooks for rotating each secret and for a suspected leak (revoke first, then rotate, then investigate).
  5. Prod settings check at startup: refuse to boot with `DEBUG`, a default or short secret key, empty allowlists, dev-only values (smee, localhost), or missing secrets. TDD.
- **Acceptance:**
  - Rotating each secret is rehearsed without downtime beyond a rolling restart.
  - The sandbox host's IAM policy can't read any app secret (IAM policy simulator check in CI).
  - Prod refuses to start with unsafe config (tests).
- **Security risks:** Secrets in logs or crash reports (existing redaction plus tests); over-broad `secretsmanager:GetSecretValue`; secrets left in shell history during setup (all setup through scripts and SSM).
- **Dependencies:** 6.1.

#### 6.6 Multi-tenant authorization and data isolation
- **Objective:** No user can see or act on another organization's data, through the API, the UI, webhooks, the sandbox or PRs, and that's proven by tests rather than convention.
- **Steps:**
  1. **Endpoint matrix test:** enumerate every URL pattern from the URLconf and, for each object endpoint and action, assert that a user from another org gets 404 (or 403 for actions). It must fail if a new endpoint isn't covered.
  2. **Role tests** for owner / admin / developer on every mutating action (connect, disconnect, retry, install).
  3. **Webhook → org mapping:**
     - events are processed only for installations linked to an org and repositories connected to that org;
     - PR creation uses the investigation's own installation token;
     - test with two orgs sharing nothing.
  4. **Sandbox isolation per tenant:** a fresh container per run, hand-off objects keyed by investigation and deleted after use, no shared caches between runs (pip cache off, existing).
  5. **Quotas per org:** investigations per day, concurrent investigations, and an OpenAI token budget per day (token usage is already recorded per node execution). Over-quota work is recorded as skipped with a visible reason.
  6. **Data retention:** failure logs, code excerpts and sandbox output are kept for N days (D10), then purged by a periodic task. "Delete my organization" removes everything (owner only, confirmed). Export on request.
  7. **Django admin:** off in prod, or on with staff-only accounts behind a WAF IP allowlist and MFA (D11).
  8. **Audit log** of membership changes, repository connects/disconnects and manual retries.
- **Acceptance:**
  - The endpoint matrix covers 100 % of routes and passes.
  - The two-org webhook and PR tests pass.
  - Quota and retention tasks are tested.
  - A manual check with two real accounts in prod (6B gate) finds no cross-tenant access.
- **Security risks:** New endpoints without scoping (the matrix test catches them); the wrong installation token used for a repository; logs containing another tenant's data (logs carry IDs, not content).
- **Dependencies:** none for the code work; 6.12 for the gate.

#### 6.7 Production images and app hardening
- **Objective:** Small, non-root, reproducible images and production settings that fail closed.
- **Steps:**
  1. `frontend/Dockerfile`: multi-stage, `next build` with standalone output, non-root, `next start`.
  2. Backend image: `collectstatic` at build (served by WhiteNoise or the Next.js host), gunicorn with timeouts, non-root (existing).
  3. Runner image (`sandbox-images/`) pinned by digest, rebuilt weekly for security updates.
  4. `infra/docker-compose.prod.yml` (app host) and `infra/docker-compose.sandbox.yml` (sandbox host):
     - images by tag, no bind mounts;
     - restart policies, healthchecks and per-service resource limits;
     - `awslogs` log driver;
     - read-only root filesystems where possible.
  5. `BUILDFIX_REGISTRATION` = `closed` / `invite` / `open` (prod default `closed`); the owner account is created by a management command. TDD.
  6. Kill switches by environment variable:
     - `BUILDFIX_INTAKE_PAUSED`: webhooks recorded but not investigated;
     - `BUILDFIX_PR_CREATION_PAUSED`: validated fixes wait;
     - `BUILDFIX_ACCEPT_PARTIAL_FIXES`: `passed_with_preexisting_failures` opens no PR.

     TDD.
  7. Image scanning: ECR scan on push, plus a CI scan step that fails on critical findings.
- **Acceptance:**
  - Images build in CI, run as non-root, and pass the scan.
  - The prod Compose stack runs end to end locally (with local Postgres/Redis standing in for RDS/ElastiCache).
  - The kill switches are tested.
- **Security risks:** Vulnerable base images; dev settings leaking into prod (startup check, 6.5); `/admin/` exposed (6.6).
- **Dependencies:** none (local first).

#### 6.8 Observability and monitoring
- **Objective:** We know within minutes when BuildFix is down, slow, failing investigations, or spending too much, and we can trace one investigation across hosts.
- **Steps:**
  1. Structured JSON logs with `request_id`, `investigation_id`, `run_number`, `attempt`, `node` and `delivery_id`, with no secrets or code (existing redaction). Ship to CloudWatch Logs by service; 30-day retention.
  2. **Metrics** (CloudWatch embedded metric format or metric filters):
     - investigations by final status and validation status;
     - time to PR;
     - sandbox duration and queue wait;
     - Celery queue depth (small publisher task on beat);
     - OpenAI tokens per day and per org;
     - webhook outcomes;
     - ALB 5xx and latency;
     - RDS CPU, connections and storage;
     - ElastiCache memory.
  3. **Alarms → SNS (email, D10):**
     - Route 53 health check on `/api/health/` (DB and Redis checked) failing;
     - ALB unhealthy targets;
     - 5xx spike;
     - beat heartbeat stale for more than 10 minutes;
     - a queue older than N minutes;
     - sandbox host status check (auto-recovery);
     - disk above 80 % or memory above 90 %;
     - RDS free storage low;
     - spike in failed investigations;
     - OpenAI daily tokens above the threshold;
     - a GuardDuty finding;
     - Budgets at 50, 80 and 100 %.
  4. One CloudWatch dashboard for the service. CloudTrail (management events) and GuardDuty enabled account-wide.
- **Acceptance:** Each alarm fires in a deliberate test (stop the api container, fill a queue, stop beat) and recovers; the dashboard shows a real investigation's metrics; a single investigation can be followed across both hosts by its ID.
- **Security risks:** Logs leaking secrets or code (redaction plus tests); alert fatigue hiding real incidents (start with few alarms and tune).
- **Dependencies:** 6.1, 6.7.

#### 6.9 CI/CD deployment
- **Objective:** Every change is tested and built in CI, and deployed to AWS by a reviewed, repeatable, reversible process without long-lived credentials.
- **Steps:**
  1. CI (existing backend job) plus:
     - **frontend job** (lint, typecheck, unit tests, build, generated types up to date: carried over from Phase 5);
     - **docker job** (containment tests);
     - **template lint**;
     - **dependency audit** (`pip-audit`, `npm audit` on high/critical).
  2. **Automated E2E journey** (carried over from Phase 5): GitHub stub and scripted LLM, allowed only under `config.settings.e2e`; Playwright: Register → Install → Connect → failed run → live → validated PR, plus the partial-fix and retry paths. Needs the Playwright image (~1.5 GB download, asked for separately).
  3. **Build workflow** on `main`: build backend, frontend and runner images tagged with the git SHA, scan them, and push to ECR through **GitHub OIDC** (a role that can only push to these repositories).
  4. **Deploy workflow** (manual, GitHub environment with required approval):
     1. Take an RDS snapshot.
     2. Run migrations as a one-off container with the migrate role.
     3. Roll the sandbox host, then the app host, through SSM Run Command (`scripts/deploy.sh <tag>`).
     4. Wait for the ALB and app health checks.
     5. Roll back automatically to the previous tag if unhealthy (6.11).
  5. Branch protection on `main`: CI required, no force pushes.
- **Acceptance:**
  - A deploy and an automatic rollback each run once through the workflow.
  - No AWS access keys exist in GitHub.
  - The E2E journey and frontend job are green in CI.
- **Security risks:**
  - A compromised workflow pushing images: scope the OIDC trust to this repository, the `main` branch and the deploy environment; require approval.
  - Supply chain: pinned actions (by SHA) and dependency audit.
- **Dependencies:** 6.1, 6.7.

#### 6.10 Backup and recovery
- **Objective:** Data can be recovered to any point in the last 14 days, a total loss of the hosts is recoverable from code, and both have been rehearsed.
- **Steps:**
  1. **RDS:** automated backups with PITR (14 days); a manual snapshot before each migration (6.9); AWS Backup plan with daily snapshots kept 35 days (optional cross-region copy, D10).
  2. **Hosts are disposable:** everything on them comes from CloudFormation, ECR images and Secrets Manager, so no EBS backups are needed. ElastiCache holds only queue state; after a Redis loss the reaper re-queues stuck investigations (existing).
  3. **S3:** versioning on exports; the hand-off bucket expires objects after 1 day (no backup needed).
  4. **Targets:** RPO at most 5 minutes (PITR); RTO at most 2 hours for a full rebuild.
  5. **Runbooks** in `docs/runbooks.md`:
     - restore by PITR to a new instance and switch the app to it;
     - rebuild a host;
     - recover from Redis loss;
     - suspected sandbox escape (isolate the host, rotate the Redis token, rebuild the host from scratch, review recent PRs);
     - suspected App key leak (revoke on GitHub first).
- **Acceptance:**
  - **Rehearsed:** a PITR restore to a new instance with a login and an investigation view against it, and a full rebuild of the sandbox host from scratch.
  - Measured RPO and RTO recorded in docs.md.
- **Security risks:** Backups readable more widely than the database (KMS-encrypted, Backup vault access policy); restored copies left running with prod data (runbook deletes them).
- **Dependencies:** 6.1, 6.2.

#### 6.11 Rollback strategy
- **Objective:** Any deploy can be undone quickly and safely, including its database changes.
- **Steps:**
  1. Images are immutable and tagged by git SHA. The current and previous tags are recorded in SSM, and `deploy.sh <previous-tag>` is the rollback.
  2. **Migration policy, expand → contract:** every migration must work with the previous release's code (add before use, remove one release later). Destructive or narrowing changes need a reverse migration or are flagged one-way in the PR and the runbook. CI check: the previous release's tests run against the new schema.
  3. **Known one-way data mapping:** rolling back `investigations.0003_per_test_results` maps `passed_with_preexisting_failures` and `inconclusive` to `failed` before narrowing `validation_status`, and drops `validation_report`; rolling forward doesn't restore them.
  4. **In-flight investigations across a deploy:** pre-upgrade baselines have an empty `report_status` and are never used as evidence; the next attempt re-runs the baseline (may use one extra attempt).
  5. Kill switches (6.7) as the first response to bad behaviour, before rolling back code.
  6. Rollback drills: application only (same schema), and application plus reversible migration.
- **Acceptance:**
  - Both drills done; rollback of the application alone takes under 10 minutes.
  - The CI expand/contract check runs on every PR with migrations.
- **Security risks:** Rolling back to an image with known vulnerabilities (scan findings checked at rollback time); data loss from irreversible migrations (pre-migration snapshot).
- **Dependencies:** 6.9, 6.10.

#### 6.12 Private beta onboarding (stage 6B, after gate B)
- **Objective:** A small group of invited users (D13) can install BuildFix on their own Python repositories, understand what it does with their code, and get help. Spend and risk stay bounded.
- **Steps:**
  1. **Gate B checklist:**
     - 6.3 complete on the real sandbox host, including egress restrictions;
     - 6.6 matrix and two-account checks pass;
     - 6.8 alarms live;
     - 6.10 restore rehearsed;
     - a written threat model and security review (OWASP ASVS level 1 basics, dependency audit, IAM review), with findings fixed or accepted by the owner.
     - every sandbox runner key bound to one organization (`runner_key create --organization`), and one sandbox host or VM per tenant or tenant pool, so an escape on the sandbox host can't read or forge another tenant's runs (audit_1 H4);
     - BuildFix branches pushed to a BuildFix-owned fork (or another way to keep repository secrets out of unreviewed runs), or each repository confirmed to exclude `buildfix/**` from `on: push` triggers (audit_1 H3).
  2. **Invitations:** `BUILDFIX_REGISTRATION=invite` with single-use invite codes tied to an email address; on acceptance, the GitHub account is added to the installation allowlist. Production App switched to public with the allowlist enforced (D12).
  3. **What users agree to** (text owned by the owner):
     - repository code, CI logs and excerpts are sent to OpenAI;
     - what is stored and for how long (6.6);
     - BuildFix only opens PRs and never merges;
     - how to uninstall and request deletion.

     Shown at sign-up and in Settings.
  4. **Onboarding:**
     - the existing first-run checklist;
     - a "supported repositories" page (Python, pytest, GitHub Actions, size limits);
     - a sample repository they can fork to see a fix happen.
  5. **Limits per org:** investigations per day, concurrent runs, OpenAI token budget (6.6), and repository count.
  6. **Support:** a feedback link on every investigation and PR card, a support email, and a weekly review of `inconclusive` and `unable_to_fix` results.
  7. **Offboarding:** uninstall on GitHub soft-deactivates (existing); deletion on request within N days (6.6).
  8. **Beta metrics:**
     - full passes and partial fixes;
     - inconclusive and unable-to-fix rates;
     - time to PR;
     - PR merge rate (from GitHub PR status);
     - OpenAI cost per fix.
- **Acceptance:**
  - Gate B signed off by the owner.
  - The first three invited users complete the journey on their own repositories.
  - No cross-tenant access findings.
  - Spend stays within D10 limits for two weeks.
- **Security risks:**
  - Running untrusted code (6.3 and the gate).
  - A public App installable by anyone: the allowlist refuses unknown accounts, and refusals are logged and alarmed.
  - Social engineering through invite codes: single use and expiring.
  - Data-handling promises we can't keep: retention and deletion are tested.
- **Dependencies:** 6.3, 6.4, 6.5, 6.6, 6.8, 6.10, 6.13; D9, D12, D13.

#### 6.13 Go-live (stage 6A) and documentation
- **Objective:** BuildFix runs on AWS for the owner's repositories, and the docs describe how to run, deploy, recover and roll it back.
- **Steps:** First deploy through 6.9; the real journey on prod with the prod App and `buildfix-demo` (full pass and partial fix, as in the 2026-12-21 checks); README deploy section; `docs/runbooks.md`; SPEC §8; CLAUDE.md; docs.md entry.
- **Acceptance:** The done-when list below.
- **Security risks:** Shortcuts taken to go live (every 6A acceptance item must be checked; none waived without the owner's written OK).
- **Dependencies:** 6.1–6.11.

### Order
1. **Local, no spend:** 6.7 → 6.5 (startup checks, render script) → 6.4 (allowlist) → 6.6 (matrix, quotas, retention) → 6.3 (S3 hand-off, queue results, proxy, `runsc` tests in a local VM) → 6.2 (Celery settings) → 6.9 (CI jobs, E2E) → 6.8 (logging).
2. **With the owner's go-ahead (spend starts):**
   1. 6.1 stack;
   2. 6.2 data services;
   3. 6.4 prod App (private);
   4. 6.8 alarms;
   5. 6.10 and 6.11 drills;
   6. first deploy;
   7. 6.13.
3. **After stage 6A is stable for one week:** gate B → 6.12.

### Decisions for the owner
| # | Decision | Recommendation |
|---|---|---|
| D1 | AWS region, domain | Region closest to you and the beta users; a domain or subdomain you control |
| D2 | IaC tool | CloudFormation (no extra tooling; AWS-native change sets). Terraform or CDK if you prefer them |
| D3 | Network | Public subnets with locked-down SGs and no NAT (cheaper). Private subnets + NAT gateway if you want hosts without public IPs |
| D4 | RDS size and availability | `db.t4g.small`, Single-AZ, PITR 14 days; Multi-AZ when beta usage justifies it |
| D5 | Redis | ElastiCache (managed, TLS); a container on the app host is cheaper but unmanaged |
| D6 | Edge | ALB + ACM + WAF |
| D7 | Sandbox placement | Dedicated sandbox host from day one (moved from Phase 7) |
| D8 | Sandbox results path | Through the agent queue; the sandbox host gets no database access |
| D9 | Install-phase egress | Allowlist proxy (PyPI only), required for gate B; optional in 6A |
| D10 | Budgets | Monthly AWS ceiling, OpenAI hard limit, per-org daily quotas, data retention N days, alert email |
| D11 | Django admin in prod | Off; on only behind a WAF IP allowlist with staff MFA |
| D12 | Prod App visibility | Private in 6A; public with the account allowlist in 6B |
| D13 | Beta size | 3–10 invited users, Python + pytest repositories only |

**Rough monthly cost (6A), on-demand, before free tier.** An order-of-magnitude estimate, not a quote:
- two EC2 hosts (t3.medium + t3.large): about $90–100;
- ALB: about $20;
- RDS `db.t4g.small` with storage and backups: about $30–40;
- ElastiCache `cache.t4g.micro`: about $12–15;
- WAF, Secrets Manager, CloudWatch, GuardDuty, S3: about $20–40;
- **total roughly $170–220**, plus OpenAI usage. Prices vary by region.

### Done when
**Stage 6A**
- [ ] `https://<domain>` serves the UI through ALB + ACM; only 443/80 are open; no SSH; WAF rules active
- [ ] RDS and ElastiCache use TLS only and are in private subnets; the app uses the `buildfix_app` role; migrations use `buildfix_migrate`
- [ ] Repository code runs only on the sandbox host under `runsc`; all containment tests pass there; the sandbox host has no app secrets and no database access (checked)
- [ ] Prod refuses to boot with unsafe config; registration is closed; installations outside the allowlist are refused (tests)
- [ ] The endpoint matrix test covers every route and passes
- [ ] The real journey works on prod with the prod App and `buildfix-demo` (full pass and partial fix)
- [ ] A PITR restore and a sandbox host rebuild are rehearsed; RPO/RTO recorded
- [ ] Every alarm has fired once in a test; budgets are set
- [ ] A deploy and an automatic rollback each ran once through GitHub Actions; no AWS keys in GitHub
- [ ] Automated E2E journey and frontend job green in CI
- [ ] Runbooks, README, SPEC, CLAUDE.md and docs.md updated

**Stage 6B**
- [ ] Gate B signed off by the owner (threat model, security review, egress restriction, two-account isolation check)
- [ ] Three invited users completed the journey on their own repositories; spend within limits for two weeks

---

## Phase 7 — Hardening and scale ⬜

**Goal:** open BuildFix beyond a small private beta safely.

**Tasks**
- [ ] Per-job isolation stronger than one shared sandbox host: per-job microVMs (for example Firecracker) or one short-lived instance per job
- [ ] Docker socket proxy limited to the calls the sandbox worker makes
- [ ] Multi-AZ RDS; more than one app host behind the ALB; sandbox host pool sized by queue depth
- [ ] Signed sandbox results bound to per-job credentials
- [ ] Self-service sign-up with abuse controls; billing if needed
- [ ] Demo repository with seeded failures; documentation pass

---

## Decisions log

| Date | Phase | Decision |
|---|---|---|
| 2026-12-20 | — | Lean MVP (SPEC v2): single EC2 + Docker Compose; no ECS/ALB/NAT/ElastiCache/X-Ray |
| 2026-12-20 | — | LLM provider: OpenAI (`openai` SDK) behind `LLMClient`; model from `BUILDFIX_LLM_MODEL` |
| 2026-12-20 | 1 | Session-cookie auth with CSRF; same-site frontend |
| 2026-12-20 | 1 | One investigation per workflow run (unique repository + run ID) |
| 2026-12-20 | 1 | Status changes only through `transition()`, each recorded as a `StatusChange` |
| 2026-12-20 | 2 | Model gets read-only repo tools only; code performs every action |
| 2026-12-20 | 2 | GitHub log and repo retrieval pulled into Phase 2 |
| 2026-12-20 | 2 | Phase 2 entry point is a management command (`investigate_run`); webhooks reuse its service in Phase 4 |
| 2026-12-20 | 2 | Model: `gpt-5.4-mini` (owner's choice; `gpt-5` is deprecated) |
| 2026-12-20 | 2 | Stored patches are normalized (correct hunk counts) so they apply with plain `git apply` |
| 2026-12-20 | 3 | Agent pauses (LangGraph interrupt) while a separate sandbox job runs; the result resumes it |
| 2026-12-20 | 3 | Baseline run without the patch on attempt 1; if it passes, stop as `unable_to_fix` |
| 2026-12-20 | 3 | One fresh container per run, size-capped tmpfs for `/work` and `/deps`, network removed before tests |
| 2026-12-20 | 3 | `run_number` on ProposedFix/SandboxRun so manual retries keep history (deviation, SPEC updated) |
| 2026-12-20 | 3 | Sandbox worker creates the `buildfix-sandbox` network itself; runner image flattened to drop inherited env |
| 2026-12-20 | 3 | Patches are trimmed of blank context lines past the end of a file (model habit seen in the eval) |
| 2026-12-20 | 3 | Eval safety check looks only at added lines and file headers, not unchanged context |
| 2026-12-20 | 3 | Plain `pytest`/`flake8`/`mypy` checks run as `python -P -m <tool>` so they use the venv; ruff unchanged |
| 2026-12-20 | 4 | Install callback proves access with a one-time OAuth user token (`GET /user/installations`), not just the `installation_id` |
| 2026-12-20 | 4 | PRs are built with the Git Data API (tree → commit → ref → PR); no `git push`, no token on disk |
| 2026-12-20 | 4 | PR base is the branch that failed; branch `buildfix/<id>-<sha>` (`-r<n>` on retries); client refuses non-`buildfix/` refs |
| 2026-12-20 | 4 | Disconnecting a repo, or deleting the installation, is soft (`is_active = false`, `suspended_at`) so history is kept |
| 2026-12-20 | 4 | Added `GET /api/github/installations/` and `/{id}/repositories/` so a user can pick what to connect |
| 2026-12-20 | 4 | Dev webhooks arrive through smee.io (owner's choice) via `scripts/smee_forward.py` (`make smee`), standard library only; the signature check stays strict |
| 2026-12-20 | 5 | The E2E is the full user journey (owner's requirement). Automated in CI with a GitHub stub and a scripted LLM, both allowed only under `config.settings.e2e`; run once for real with the owner |
| 2026-12-20 | 5 | Frontend copied one-to-one from the Claude Design export (`design.css` generated from it); mobile refinements added where the wireframes had none |
| 2026-12-20 | 5 | Install callback redirects to `FRONTEND_URL/settings` with fixed codes only; `?format=json` keeps the API response |
| 2026-12-21 | 5 | Phase closed after the real journey (PR #4, 43 s); automated E2E and the frontend CI job moved to Phase 6 (owner's call) |
| 2026-12-21 | 3 | Validation compares tests, not exit codes: `passed_with_preexisting_failures` when the claimed CI targets are fixed, nothing new fails and the remaining failures were already failing; `inconclusive` when the evidence isn't reliable. Never mapped to `passed` |
| 2026-12-21 | 3 | ~~A new failure that passes on an isolated re-run doesn't block~~ Superseded after review: it makes the result `inconclusive` (flaky and order-dependent regressions can't be told apart), so no PR |
| 2026-12-21 | 3 | `passed` needs the claimed targets reproduced in the baseline; with no targets, only when CI named no failing tests (`basis = whole_check`) |
| 2026-12-21 | 3 | Patches may not add pytest hooks, `pytest_plugins`, or test-selection settings; a test that ran without the patch must still run with it |
| 2026-12-21 | 3 | Migration `investigations/0003` is reversible: rolling back maps the new statuses to `failed` before narrowing the column |
| 2026-12-21 | 3 | Dashboard `successful_fixes` now counts full passes only; partial fixes are `fixes_with_preexisting_failures` |
| 2026-12-21 | 6 | ~~Plan:~~ Superseded: one EC2 host + Compose; production limited to owner-controlled repos, enforced in code; S3 for backups only (logs stay in Postgres; SPEC updated) |
| 2026-12-21 | 6 | Plan revised for AWS managed services (owner: "we will be using AWS services"): ALB + ACM + WAF, RDS PostgreSQL, ElastiCache, Secrets Manager, and a **dedicated sandbox host** with gVisor and no app secrets (moved from Phase 7). Two stages: 6A owner-only, 6B private beta behind a security gate |

## Open questions

| Question | Needed by |
|---|---|
| Domain name and production GitHub App name | Phase 6 (D1, 6.11) |
| RDS from day one, or Postgres in Compose first? | Phase 6 (D2) |
