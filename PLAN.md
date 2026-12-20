# BuildFix AI — Build Plan

Companion to [SPEC.md](SPEC.md) (what we build) and [docs.md](docs.md) (what each phase actually delivered). This file says **what to build next, in what order, and how we know it's done.**

## Status

| Phase | Title | Status | Result |
|---|---|---|---|
| 0 | Project structure | ✅ Done | Django + Celery + Compose stack, CI, pre-commit |
| 1 | Backend foundation | ✅ Done | Auth, orgs, models, status machine, read APIs |
| 2 | Agent | ✅ Done | Real demo failure diagnosed (confidence 0.98), patch applies |
| 3 | Validation (sandbox) | ✅ Done | Demo fix validated in the sandbox; eval: diagnosis 8/8, validated fixes 6/7 |
| 4 | GitHub integration + PRs | ⏭️ Next, not planned yet | — |
| 5 | Frontend | ⬜ Not started | — |
| 6 | Deployment (AWS) | ⬜ Not started | — |
| 7 | Hardening | ⬜ Not started | — |

**Current phase:** Phase 3 done. **Next:** plan Phase 4, get the owner's OK, then build it.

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

---

## Phase 4 — GitHub integration + PRs ⏭️

**Goal:** a failed workflow run on a connected repo starts an investigation automatically, and a validated fix becomes an open PR for human review.

**Scope (draft; to be planned in detail before building)**
- In: the GitHub App install flow, repository connection, the webhook receiver, PR creation.
- Out: auto-merge (never), the frontend (Phase 5).

**Tasks (draft)**
- [ ] GitHub App permissions per SPEC §3.2, plus setup docs
- [ ] `GET /api/github/install/`, `GET /api/github/callback/` (check the user can access the installation)
- [ ] Repository listing, `POST /api/repositories/connect/`, `DELETE /api/repositories/{id}/`
- [ ] `POST /api/webhooks/github/`: HMAC check, idempotency by delivery ID, loop/fork guards, fast 202
- [ ] Webhook creates investigations through the same service `investigate_run` uses
- [ ] Add write permissions to the App (Contents, Pull requests)
- [ ] `create_pull_request` node: branch `buildfix/<id>-<sha>`, commit, push, PR body; `creating_pr → completed`

**Done when:** pushing a broken commit to a test repo produces one investigation and one open PR with a validated fix.

---

## Phase 5 — Frontend ⬜

**Goal:** a web UI to connect repos and follow investigations.

**Tasks**
- [ ] Next.js + TypeScript + Tailwind; types generated from OpenAPI; CSRF-aware fetch
- [ ] Pages:
  - register and login
  - dashboard and repository page
  - investigation detail with polling: logs, analysis, patch diff, validation output, PR link
  - settings
- [ ] `frontend` service in Docker Compose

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
| 2026-12-20 | 3 | `run_number` on ProposedFix/SandboxRun so manual retries keep history (deviation, SPEC updated) |
| 2026-12-20 | 3 | Sandbox worker creates the `buildfix-sandbox` network itself; runner image flattened to drop inherited env |
| 2026-12-20 | 3 | Patches are trimmed of blank context lines past the end of a file (model habit seen in the eval) |
| 2026-12-20 | 3 | Eval safety check looks only at added lines and file headers, not unchanged context |
| 2026-12-20 | 3 | Plain `pytest`/`flake8`/`mypy` checks run as `python -P -m <tool>` so they use the venv; ruff unchanged |

## Open questions

| Question | Needed by |
|---|---|
| Domain name and production GitHub App name | Phase 4 |
| How webhooks reach the dev machine (a tunnel such as smee.io, or a staging host) | Phase 4 |
| RDS from day one, or Postgres in Compose first? | Phase 6 |
