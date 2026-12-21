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
| 5 | Frontend | 🚧 In progress: UI built; E2E journey next | — |
| 6 | Deployment (AWS) | ⬜ Not started | — |
| 7 | Hardening | ⬜ Not started | — |

**Current phase:** Phase 4 done. **Next:** Phase 5 (frontend), planned below; waiting for the owner's OK to build.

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
- [ ] Real check on GitHub with a repo that has an unrelated failing test (needs the owner's OK; uses OpenAI)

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

## Phase 5 — Frontend 🚧 (in progress)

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
- [ ] E2E stand-ins: GitHub stub container, scripted LLM recorded from a real demo run, `config.settings.e2e`, configurable GitHub URLs with guards (+ backend tests that `dev`/`prod` refuse them)
- [ ] E2E journey (Playwright): Register → Install → Connect → Trigger failed run → Watch live → Validated PR; plus a short retry test (a scripted bad patch ends `unable_to_fix`, **Retry** in the UI starts a new run)
- [ ] CI `frontend` job: lint, typecheck, unit tests, build, generated types up to date. CI `e2e` job: builds the sandbox image, brings up the Compose stack with the `e2e` profile, and runs the journey
- [ ] Real run B with the owner (paid; writes to `buildfix-demo`); results in docs.md
- [ ] README, CLAUDE.md commands, SPEC, docs.md

### Done when
- [ ] `make up` serves the UI at `http://localhost:3000`, and every API call goes through the proxy (same origin)
- [ ] **Automated journey (A) passes locally and in CI:** Register → Install GitHub App → Connect repository → Trigger failed workflow → Watch investigation (live, no reloads) → See validated PR (before failed, after passed, one PR on a `buildfix/` branch, not merged)
- [ ] **Real journey (B) done once with the owner** against real GitHub and OpenAI, ending in a real PR on `buildfix-demo`
- [ ] An investigation page updates live while the agent runs, then stops polling at a final status, and shows root cause, diff, sandbox before/after, agent steps, logs and the PR link
- [ ] Retry works from the UI; Disconnect and Connect work for admins and are hidden for developers
- [ ] Tests:
  - signed-out users are redirected
  - an external `next` is ignored
  - model or log text containing HTML or `<script>` shows as text
  - a non-GitHub link isn't rendered as a link
  - CSRF header is sent on unsafe requests
- [ ] Lint, typecheck, unit tests and build pass locally and in CI

---

## Phase 6 — Deployment (AWS) ⬜

**Goal:** the MVP running on a single EC2 instance.

**Tasks**
- [ ] Production Docker Compose (gunicorn, Next.js, Caddy for HTTPS)
- [ ] AWS resources:
  - EC2 instance with an IAM role
  - RDS PostgreSQL, if the budget allows
  - S3 for logs and artifacts, and ECR repositories
  - CloudWatch logs and basic alarms
  - secrets in SSM Parameter Store
- [ ] Block instance metadata from sandbox containers
- [ ] Deploy script and README docs

---

## Phase 7 — Hardening ⬜

**Goal:** safe enough to point at repositories we don't control.

**Tasks**
- [ ] Sandbox review: a dedicated host plus gVisor, and egress limits for the install phase
- [ ] Rate limits on the webhook; failure-handling review
- [ ] Demo repository with seeded failures
- [ ] Documentation pass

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
| 2026-12-21 | 3 | Validation compares tests, not exit codes: `passed_with_preexisting_failures` when the claimed CI targets are fixed, nothing new fails and the remaining failures were already failing; `inconclusive` when the evidence isn't reliable. Never mapped to `passed` |
| 2026-12-21 | 3 | ~~A new failure that passes on an isolated re-run doesn't block~~ Superseded after review: it makes the result `inconclusive` (flaky and order-dependent regressions can't be told apart), so no PR |
| 2026-12-21 | 3 | `passed` needs the claimed targets reproduced in the baseline; with no targets, only when CI named no failing tests (`basis = whole_check`) |
| 2026-12-21 | 3 | Patches may not add pytest hooks, `pytest_plugins`, or test-selection settings; a test that ran without the patch must still run with it |
| 2026-12-21 | 3 | Migration `investigations/0003` is reversible: rolling back maps the new statuses to `failed` before narrowing the column |
| 2026-12-21 | 3 | Dashboard `successful_fixes` now counts full passes only; partial fixes are `fixes_with_preexisting_failures` |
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

## Open questions

| Question | Needed by |
|---|---|
| Domain name and production GitHub App name | Phase 4 |
| RDS from day one, or Postgres in Compose first? | Phase 6 |
