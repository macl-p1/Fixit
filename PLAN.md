# BuildFix AI — Build Plan

Companion to [SPEC.md](SPEC.md). One phase at a time: explain the plan, build it with tests, then add an entry to [docs.md](docs.md). Tick tasks as they land.

**Current phase:** Phase 3 — Validation: complete. Next: plan Phase 4 (GitHub integration and PR creation)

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

## Phase 2 — Agent ✅

**Goal:** the agent reliably diagnoses a *real* GitHub Actions failure and produces a sensible patch that applies cleanly. No sandbox execution and no PR creation yet.

### Scope (owner's deliverables)
1. LangGraph workflow
2. GitHub API integration for retrieving logs (pulled forward from Phase 4)
3. Log analysis with the OpenAI API
4. Repository file retrieval
5. Structured root cause analysis
6. Patch generation
7. Agent outputs persisted into the existing models
8. Celery integration with status tracking
9. Tests for the entire agent workflow

**Out of scope:** running tests or any repo code (Phase 3), PR creation (Phase 4), webhooks and the install flow (Phase 4), frontend.

### How an investigation is started in Phase 2
There are no webhooks yet. A management command creates the investigation and queues it:

```bash
python manage.py investigate_run --repo owner/name --run-id 123456789 --org 1
```

It looks up the App installation for the repo through the GitHub API, creates or reuses `GitHubInstallation` and `Repository`, creates the `Investigation` (or reuses it, since there's one per run), and queues `agent.run_investigation`. Phase 4's webhook will call the same service function.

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
        → validating     [finalize_investigation]      Phase 2 stops here with reason
                                                        "patch ready; awaiting sandbox validation (Phase 3)"
any unhandled error → failed (reason recorded)
```

Phase 2 deliberately ends in `validating`. Phase 3 adds `validate_patch` / `evaluate_validation` after it, and LangGraph's checkpoint lets those runs continue. Until then, `validating` is the "patch ready" state, and the dashboard counts it as in progress.

### Components

| Where | What |
|---|---|
| `apps/github_integration/client.py` | GitHub App JWT (PyJWT, RS256) → installation token (in-memory cache, ~50 min, never stored or logged). Thin `httpx` client with a host allowlist (`api.github.com`, `codeload.github.com`, GitHub's log-storage redirect hosts). Methods: `get_repo_installation`, `get_workflow_run`, `list_failed_jobs`, `download_job_log` (5 MB cap), `download_tarball` (100 MB cap). |
| `apps/agent_service/redact.py` | Masks tokens (`gh*_`, `sk-`, AWS keys, JWTs, private-key blocks, `password=`/`token=` assignments, URL credentials). Runs before anything reaches the LLM, DB or app logs. |
| `apps/agent_service/log_parser.py` | Deterministic: strips timestamps/ANSI, finds the failed step and its `##[group]Run` command, error lines, Python tracebacks, file paths, pytest node IDs; keeps a bounded excerpt (~40 KB) around errors. |
| `apps/agent_service/workspace.py` | Temp workspace per investigation: safe tarball extraction (rejects absolute paths, `..`, symlinks/hardlinks, devices; size and file-count caps), then cleanup. Never executes anything from the repo. |
| `apps/agent_service/tools.py` | Read-only tools the model may call: `list_files(dir)`, `read_file(path, start, end)`, `search_code(pattern)`. Paths are confined to the workspace, outputs are size-capped, and the number of calls is capped (default 15). |
| `apps/agent_service/patching.py` | Patch rules (SPEC §3.5: in-repo paths, no `.github/**` unless that's the root cause, no secret/key files, no skip/xfail/deleted tests, ≤5 files, ≤200 lines), then `git apply --check` in the workspace. `git` is our binary, run with an argument list (no shell), a timeout and no repo hooks; it applies a diff and runs no repo code. |
| `apps/agent_service/llm/` | `LLMClient` protocol; `OpenAIClient` (official SDK, Responses API, `responses.parse` with Pydantic for structured output, function tools for the read-only tools, explicit reasoning effort, handling for incomplete and refused responses, token usage); `FakeLLMClient` that replays scripted responses for tests. |
| `apps/agent_service/schemas.py` | Pydantic: `ErrorAnalysis`, `RootCause`, `PatchProposal`. |
| `apps/agent_service/state.py` | `AgentState` TypedDict, SPEC §4.2 fields plus `attempts` and `workspace_path`. |
| `apps/agent_service/prompts/` | Versioned prompt files. Untrusted text goes in delimited blocks, with an instruction to ignore directions inside them. |
| `apps/agent_service/nodes/` | One module per node. Each node is wrapped by a recorder that writes an `AgentExecution` (start/finish, duration, token usage, short summaries, error) and does status transitions. |
| `apps/agent_service/graph.py` | LangGraph `StateGraph` wiring and conditional edges. Checkpointer: `PostgresSaver` (thread id = investigation id); `MemorySaver` in tests. |
| `apps/agent_service/tasks.py` | Celery `agent.run_investigation(investigation_id)`: idempotent (skips final investigations; resumes from the checkpoint if interrupted), `acks_late`, soft time limit 10 min. |
| `apps/agent_service/management/commands/investigate_run.py` | The CLI entry point above. |
| `evals/fixtures/` + `make eval` | Small Python repos with seeded failures and recorded CI logs (ImportError, NameError, failing assertion, missing dependency, syntax error, ruff error, environment-only failure, prompt injection in the log). Runs the graph with real OpenAI and fake GitHub. Reports category accuracy, how often the patch applies, attempts and tokens. Costs money, so it's run only with the owner's OK. |

### What gets persisted
- `Investigation`: `failure_logs` (redacted excerpt), `error_type`, `root_cause`, `affected_files`, `explanation`, `confidence`, `status`/`status_reason`, `retry_count`, timestamps.
- `ProposedFix` per attempt: `patch`, `explanation`, `files_changed`, `validation_status` (`pending` when it applies cleanly; `rejected` or `patch_failed` with the reason in `validation_output`).
- `AgentExecution` per node run; `StatusChange` per transition (already automatic).

### Settings / env (new)
`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_PATH`, `BUILDFIX_LLM_MODEL`, `BUILDFIX_LLM_REASONING_EFFORT` (default `medium`; `high` for patches), `AGENT_MAX_TOOL_CALLS` (15), `AGENT_MAX_LOG_BYTES` (5 MB), `AGENT_MAX_TARBALL_BYTES` (100 MB), `AGENT_TIMEOUT_SECONDS` (600). Existing: `OPENAI_API_KEY`, `BUILDFIX_MAX_PATCH_ATTEMPTS`, `BUILDFIX_MIN_CONFIDENCE`.

Dependencies: none new (`langgraph`, `langgraph-checkpoint-postgres`, `openai`, `httpx`, `pyjwt[crypto]` are already installed). `git` is added to the backend Docker image.

### Tests (test-first)
- **Unit:** redaction corpus, log parser on real-shaped Actions logs, tarball extraction attacks (`../`, absolute paths, symlinks, oversized), tool path confinement and caps, every patch rule, `git apply --check` pass/fail, GitHub client (respx: JWT → token, pagination, log redirect, host allowlist rejection, 404 expired logs), OpenAI adapter (respx against the HTTP API: parse, incomplete, refusal, tool-call loop, token usage).
- **Node tests** with `FakeLLMClient` and respx GitHub.
- **Whole-workflow tests:** happy path to `validating` with a stored patch; low confidence → `unable_to_fix`; patch fails twice, then applies (retry_count 2); 3 bad patches → `unable_to_fix`; GitHub error → `failed`; prompt injection in a log doesn't change the tool calls or outputs; a re-delivered task is a no-op; resume after a simulated crash.
- **Celery:** eager task drives status; `AgentExecution` and `StatusChange` rows written; secrets never appear in any stored field.
- **Real-world check (manual, with your OK):** `investigate_run` against a real failing run on a demo repo, using the real GitHub App and OpenAI.

### Prerequisites from the owner
1. Create a **GitHub App** (dev). Phase 2 needs read-only permissions: Actions *read*, Contents *read*, Metadata *read*; write permissions get added in Phase 4. Install it on a test repo. Put the App ID and private-key path in `.env`.
2. An **OpenAI API key** and the model name in `.env`.
3. A **demo repo** with a failing Python workflow. I can generate one (small package + pytest + a seeded bug) for you to push.

### Build order
- [x] Redaction + log parser
- [x] Workspace + tools + patching
- [x] GitHub client
- [x] LLM client + schemas + prompts
- [x] Nodes + recorder
- [x] Graph + checkpointer
- [x] Celery task + management command
- [x] Whole-workflow tests
- [x] Eval fixtures + `make eval`
- [x] Real-run check: `macl-p1/buildfix-demo` run 50607301957 diagnosed correctly, patch applies and fixes the tests
- [x] docs.md entry

**Done when:** (a) all tests pass with no network; (b) on the eval fixtures, root-cause `error_type` and affected files are right for ≥ 80% of fixable cases, ≥ 70% produce a patch that passes the rules and `git apply --check`, the environment-only and injection cases end in `unable_to_fix` without following injected instructions; (c) one real GitHub Actions failure on the demo repo is diagnosed correctly and gets a sensible patch, visible through `/api/investigations/{id}/`.

## Phase 3 — Validation (built; paid real runs pending approval)

**Goal:** run the failing check with the agent's patch in an isolated Docker container. A patch only counts as a fix if the check passes there. Failures feed the retry loop (3 patch attempts in total).

**Out of scope:** PR creation (Phase 4), a dedicated sandbox host with gVisor (Phase 7), an egress proxy (postponed by the lean spec).

### Flow and statuses

```
… identify_root_cause → generating_patch [generate_patch]   (Phase 2: rules + git apply --check)
   → validating  [apply_patch]          copy the pristine workspace → attempt-N/, plain `git apply`
                                         ├─ doesn't apply → retrying (counts as an attempt)
                 [validate_patch]       queue a sandbox job and pause the graph (LangGraph interrupt)
                     sandbox worker:     baseline run (attempt 1 only) + patched run → SandboxRun rows
                                         → re-queues agent.run_investigation, which resumes the graph
                 [evaluate_validation]  baseline passed  → unable_to_fix ("failure did not reproduce")
                                         install failed   → unable_to_fix ("dependencies could not be installed")
                                         patched run exit 0 → fix passed
                                         otherwise        → retrying with the test output as feedback
   → retrying [retry_patch] → generating_patch …   (max 3 attempts, then unable_to_fix)
   fix passed → finalize: stays `validating`, fix marked `passed`, reason
                "Validated: the check passes in the sandbox. PR creation arrives in Phase 4."
```

- **The agent doesn't wait on Docker.** `validate_patch` pauses the graph with LangGraph's `interrupt()`, and the agent task returns. When the sandbox job finishes, it stores its result and re-queues the agent, which resumes from the checkpoint. That keeps agent tasks short (the 10-min limit stays) and survives restarts. A lost job is caught by the reaper.
- **Baseline run:** on the first attempt, the sandbox also runs the check *without* the patch. If it already passes there, the failure can't be reproduced, so no patch can be validated, and we stop as `unable_to_fix` instead of "fixing" an environment problem. The result is cached, so retries don't repeat it.
- **Phase 3 end state:** a validated fix leaves the investigation in `validating` with a `passed` fix and the reason above. Phase 4 adds `creating_pr → completed` after it. The runner treats "validating with a passed fix" as done, and "validating with a pending sandbox job" as waiting.

### Sandbox design (`apps/sandbox_service/`)

| Piece | What it does |
|---|---|
| `sandbox-images/python3.12/Dockerfile` → `buildfix-sandbox:py3.12` | `python:3.12-slim`, non-root user 10001, `pytest`, `ruff`, `flake8`, `mypy`, coreutils `timeout`. No git, no compilers beyond what slim ships, no credentials. Built by `make sandbox-image` and in CI. |
| Hand-off | The agent worker writes `attempt-N.tar` (patched workspace) to a **shared named volume** `workspaces`, mounted in `worker` and `sandbox-worker`. The sandbox worker never needs GitHub or OpenAI credentials. In production this moves to S3 once the sandbox gets its own host (Phase 7). |
| `executor.py` (sandbox worker only) | Uses the Docker SDK. **One fresh container per run:**<br>1. create: image, `sleep infinity`, user `10001:10001`, `read_only=True`, `cap_drop=ALL`, `security_opt=[no-new-privileges]` (default seccomp + AppArmor stay on), `mem_limit=2g` (no swap), `nano_cpus=2`, `pids_limit=256`, tmpfs mounts sized and owned by 10001: `/work` 1 GB, `/deps` 2 GB, `/tmp` 512 MB (size-capped tmpfs is the disk limit), empty environment (`HOME=/tmp`, `PIP_NO_CACHE_DIR=1`, `PYTHONDONTWRITEBYTECODE=1`), runtime from `SANDBOX_RUNTIME` (`runc` now, `runsc` later). No host mounts, no Docker socket.<br>2. start; `put_archive` the workspace tar into `/work`.<br>3. **install phase** (on network `buildfix-sandbox`): create a venv in `/deps` and install dependencies, wrapped in `timeout 240`.<br>4. **disconnect the network**, verify the container has no route out, then the **test phase**: run the check wrapped in `timeout 180`.<br>5. collect exit code, stdout/stderr (redacted, last 20 KB) and the junit summary; force-remove the container; delete the tar.<br>A watchdog kills the container if the outer deadline passes. |
| `install.py` | Picks the install command: `requirements*.txt` (incl. `-dev`/`-test`) → `pip install -r …`; otherwise `pyproject.toml`/`setup.py` → `pip install -e ".[test]"`, falling back to `pip install -e .`. |
| `commands.py` | Runs the failed step's command from the log only if it matches an allowlist: `pytest …`, `python -m pytest …`, `ruff check …`, `ruff format --check …`, `flake8 …`, `mypy …`. Arguments may contain only safe characters (no `; & \| $ \` < >`). It's run as an argument list, never through a shell. Otherwise: `python -m pytest -q`. pytest always gets `--junitxml` and `-p no:cacheprovider`. |
| `tasks.py` | `sandbox.run_validation(investigation_id, attempt)`: idempotent via a unique `SandboxRun(investigation, attempt, kind)`, `acks_late`. When done, re-queues `agent.run_investigation`. |
| Model `SandboxRun` | investigation, proposed_fix (nullable), kind (`baseline`/`patched`), command, install_command, phase reached, exit_code, timed_out, duration_ms, output_tail (redacted), junit summary (tests/failures/errors), image, created/finished. Shown in the API under the investigation and in `/logs/`. |
| `sandbox-worker` service | Runs as uid 10001 with the Docker socket's group (`group_add`) instead of root, the shared `workspaces` volume mounted, and no GitHub or OpenAI settings in its environment. |

### API and housekeeping
- `POST /api/investigations/{id}/retry/` (org members, rate-limited): only for `failed` or `unable_to_fix`. It resets to `pending` through a dedicated `reset_for_retry()` that records a `StatusChange`, bumps a new `Investigation.run_number` (so LangGraph starts a fresh thread `investigation-{id}-run-{n}`), keeps earlier fixes and sandbox runs, and queues the agent.
- **Stuck reaper** (`celery beat`, every 5 min): any non-final investigation with no status change for 30 min, and no sandbox job still running, becomes `failed` ("timed out").
- **Compose:** new `beat` service, `workspaces` volume, `buildfix-sandbox` network, `make sandbox-image`.

### Settings / env (new)
`SANDBOX_IMAGE` (`buildfix-sandbox:py3.12`), `SANDBOX_RUNTIME` (`runc`), `SANDBOX_NETWORK` (`buildfix-sandbox`), `SANDBOX_CPUS` (2), `SANDBOX_MEMORY` (`2g`), `SANDBOX_PIDS` (256), `SANDBOX_WORK_SIZE` (`1g`), `SANDBOX_DEPS_SIZE` (`2g`), `SANDBOX_INSTALL_TIMEOUT` (240), `SANDBOX_TEST_TIMEOUT` (180), `SHARED_WORKSPACE_DIR` (`/workspaces`), `STUCK_INVESTIGATION_MINUTES` (30).

No new Python dependencies (`docker` is already installed).

### Tests (test-first)
- **Unit, with a fake Docker client:** the exact container options (user, read-only, cap-drop, no-new-privileges, limits, tmpfs sizes, empty env, no mounts or socket, runtime); network disconnected before the test phase; timeouts kill and record `timed_out`; output redacted and truncated; container always removed (also on errors); command allowlist (accepted forms, rejected shell metacharacters, fallback); install-command detection; junit parsing.
- **Docker integration** (`@pytest.mark.docker`, real image; run in CI):
  - A passing repo exits 0 and a failing repo exits non-zero.
  - Escape attempts are contained:
    - network access during tests fails
    - writing outside `/work` and `/deps` fails (read-only root)
    - the container runs as uid 10001 with no capabilities
    - environment variables hold no secrets
    - no Docker socket inside
  - Resource abuse is contained: a fork bomb hits the PID limit, a memory hog is killed, an endless loop is stopped by the timeout, and an oversized write fills only the tmpfs.
- **Whole workflow with `FakeSandbox`:**
  - passes on the first try
  - fails, then passes, with the test output in the retry prompt
  - 3 failed validations → `unable_to_fix`
  - baseline already passes → `unable_to_fix`
  - install fails → `unable_to_fix`
  - sandbox timeout → retried
  - pause → sandbox job → resume, including a duplicated job delivery
  - retry API, including permissions and wrong-status cases
  - the reaper marks a stuck investigation failed
- **Real check (with your OK):**
  - the demo repo end to end: `validating` with a `passed` fix, and the sandbox shows 4 tests passing
  - `make eval ARGS="--yes --sandbox"` gives the first **validated-fix rate** on the fixtures

### Build order
- [x] Runner image + `make sandbox-image`
- [x] Command allowlist + install detection
- [x] Executor with the fake client
- [x] Docker integration and escape tests
- [x] `SandboxRun` model + sandbox task + hand-off volume
- [x] Nodes (`apply_patch`, `validate_patch` with interrupt, `evaluate_validation`) + runner resume
- [x] Retry API + reaper + beat
- [x] Compose / CI updates
- [x] Whole-workflow tests
- [x] Demo + eval with sandbox (real OpenAI calls, approved 2026-12-20): demo validated; eval 8/8 diagnosis, 5/7 validated, then 6/7 on rerun; fixes for patch format, eval scoring and bare `pytest` in the venv
- [x] docs.md entry

**Done when:** (a) all tests pass, including the Docker-marked ones in CI; (b) on the demo repo, the agent's patch is validated in the sandbox (`passed`, tests green) and the investigation shows it; (c) a deliberately bad patch ends in `unable_to_fix` after 3 attempts with each attempt's sandbox output stored; (d) every escape test is contained.

### Security notes (from SPEC §3.6)
- **The Docker socket is root on its host.** Only `sandbox-worker` mounts it. It holds no GitHub or OpenAI credentials, and nothing it launches gets the socket.
- The install phase has open internet; the egress proxy is postponed by the lean spec. Install scripts can run arbitrary code inside the container, with no secrets and with CPU, memory, time and PID limits, then lose the network before tests. Until Phase 7 (dedicated hardened host + gVisor), **run only repositories you trust**.
- On EC2 (Phase 6), block the instance metadata endpoint from containers (IMDSv2 with hop limit 1 plus a `DOCKER-USER` iptables rule).

## Phase 4 — GitHub integration
- [ ] GitHub App (permissions per SPEC §3.2) and setup docs
- [ ] App JWT + short-lived installation tokens; host-allowlisted HTTP client
- [ ] `GET /api/github/install/`, `GET /api/github/callback/` (verify the user can access the installation)
- [ ] Repository listing, `POST /api/repositories/connect/`, `DELETE /api/repositories/{id}/`
- [ ] `POST /api/webhooks/github/`: HMAC check, idempotency by delivery ID, loop/fork guards, fast 202
- [ ] Webhook creates investigations through the same service `investigate_run` uses (log retrieval and repo download already exist from Phase 2)
- [ ] Add write permissions to the App (Contents, Pull requests)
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
| 2026-12-20 | GitHub log + repo retrieval pulled into Phase 2; Phase 2 runs end in `validating` ("patch ready") until the sandbox lands |
| 2026-12-20 | Model: `gpt-5.4-mini` (owner's choice; `gpt-5` is deprecated) |
| 2026-12-20 | Stored patches are normalized (correct hunk counts) so they apply with plain `git apply` |
| 2026-12-20 | Phase 3: agent pauses (LangGraph interrupt) while a separate sandbox job runs; sandbox results resume it |
| 2026-12-20 | Phase 3: baseline run without the patch on attempt 1; if it passes, stop as `unable_to_fix` (not reproducible) |
| 2026-12-20 | Phase 3: one fresh container per run, size-capped tmpfs for `/work` and `/deps`, network removed before tests |
| 2026-12-20 | `run_number` on ProposedFix/SandboxRun so manual retries keep history (deviation, SPEC updated) |
| 2026-12-20 | Sandbox worker creates the `buildfix-sandbox` network itself; runner image flattened to drop inherited env |
| 2026-12-20 | Phase 2 entry point is a management command (`investigate_run`); webhooks reuse its service in Phase 4 |

## Open questions
- Domain name and GitHub App name (Phase 4).
- RDS from day one, or Postgres in Compose first (Phase 6)?
