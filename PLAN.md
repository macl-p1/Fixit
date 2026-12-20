# BuildFix AI — Build Plan

Companion to [SPEC.md](SPEC.md). One phase at a time: explain the plan, build it with tests, then add an entry to [docs.md](docs.md). Tick tasks as they land.

**Current phase:** Phase 3 — Validation (Phase 2 done 2026-12-20, including the real-run check)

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

## Phase 3 — Validation
- [ ] `apps/sandbox_service/`: runner image (Python 3.12, non-root, pytest)
- [ ] Workspace prep: safe extraction, dependency detection, cleanup
- [ ] Docker run with limits (CPU, memory, PIDs, disk, timeout), cap-drop, no-new-privileges, read-only root, network only for install, `--network=none` for tests
- [ ] Apply the stored (normalized) patch in the sandbox with plain `git apply`
- [ ] `validate_patch` and `evaluate_validation` nodes after `validating`; test failures feed `retry_patch` (3-attempt limit shared with Phase 2's apply-check retries)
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
| 2026-12-20 | Phase 2 entry point is a management command (`investigate_run`); webhooks reuse its service in Phase 4 |

## Open questions
- Domain name and GitHub App name (Phase 4).
- RDS from day one, or Postgres in Compose first (Phase 6)?
