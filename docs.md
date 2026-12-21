# BuildFix AI — Build log

One entry per phase: what was built, what changed from [SPEC.md](SPEC.md) / [PLAN.md](PLAN.md), and what's new. Newest first.

---

## Review fixes: test-failure diff (2026-12-21)

A read-only review found 4 high, 4 medium and 4 low issues in the uncommitted diff engine. All are fixed, each with regression tests.

### High
- **H1, forged results.** `check_patch_rules` rejects any added `def pytest_…` hook or `@hookimpl` and any added `pytest_plugins` in any Python file (a plugin can live anywhere). It also rejects added test-selection settings and flags in `pytest.ini` / `pyproject.toml` / `setup.cfg` / `tox.ini` (`addopts`, `testpaths`, `python_files`, `norecursedirs`, `-p`, `-x`, `--maxfail`, `-k`, `-m`, …). Only added lines are checked, so existing settings stay.
- **H2, tests that disappear.** Any test in the baseline that doesn't run with the patch rejects it. So does a smaller test count, which covers tests without an identity. `importorskip`, `__test__ = False`, `skipTest` and `pytest.exit` are now patch-rule rejections.
- **H3, target reproduction.** `passed` now needs each claimed target to have failed in a readable baseline. CI's `ERROR path.py` lines become module targets, which count as fixed only when every test in the module runs and passes. An environment repair (CI failed an assertion, the sandbox couldn't collect) is `inconclusive`. With no targets, `passed` needs CI to have named no failing tests and the baseline to show a test failure; the basis (`whole_check`) is stated in the PR.
- **H4, flaky regressions.** A new failure that passes on its own is now `inconclusive`: no PR. It stays visible as "potentially flaky" in the report and the UI. The isolated re-run is kept.

### Medium
- **M1, changed failures.** Each failing test stores `failure: {kind, exception}` (call/setup/teardown/collection plus the exception type from the traceback's last line). No message or trace is kept. A pre-existing failure whose outcome, kind or exception changes is a regression.
- **M2, wording.** The PR and UI now say "The PR does not modify the remaining failing tests or their associated fixtures. Changes to shared production code may still affect them."
- **M3, migration.** `investigations/0003` maps the new statuses to `failed` before narrowing on rollback. Tested forward, back and forward again on SQLite and PostgreSQL 16 with both new statuses in the data.
- **M4, unmatched targets.** A target missing from both runs (cut parametrized IDs, progress prefixes, ambiguous matches) is `inconclusive`. Only a target present before and missing after is `failed`.

### Low
- **L1, matching.** Suffix matching needs one consistent folder offset across all matched CI tests. Mixed exact and suffix matches, different offsets, or a sandbox that also has tests in the CI path's own top folder are ambiguous.
- **L2, re-runs.** The isolated re-run keeps the CI command's `-c`/`--config-file`, `--rootdir`, `-p`, `-o` and `--import-mode`, and swaps only the test selection. It is checked again by `is_allowed_rerun`.
- **L3, lists.** Investigation lists, dashboard activity and the investigation detail carry `fix_status`; repositories carry `latest_fix_status`. A partial fix shows a "Partial fix" warning badge. The dashboard says "Full passes", and full passes plus partial fixes equal completed investigations. `evals.py` explains why only `passed` counts.
- **L4, stale baselines.** A baseline runs whenever the run has none, which also fixes an older bug: no baseline ran when attempt 1 never reached the sandbox. It also runs when the only baseline is a pytest one from before per-test results. Stale data is never evidence. The Phase 6 deploy notes in PLAN.md cover in-flight investigations and the rollback.

### Verified
- Backend: 690 passed, 1 skipped on SQLite; 691 passed on PostgreSQL 16 (throwaway container). ruff, ruff format and mypy are clean, and `makemigrations --check` is clean.
- Real Docker (`make test-docker`): 11 passed, including every containment test and real pytest fingerprints.
- Frontend: 47 Vitest tests; ESLint and `tsc` clean.
- Not done: a real GitHub run. It needs the owner's OK.

### What's new
- `apps/agent_service/validation_policy.py`: `match_tests`, failure fingerprints, `basis`, disappeared tests.
- `log_parser.ParsedLog.collection_errors`.
- `nodes/validate.py`: `needs_baseline` and `latest_baseline`.
- `investigations/services.with_fix_status`; `fix_status` and `latest_fix_status` in the API.
- Frontend: `RunStatus` badge.
- Tests: `tests/test_migrations.py`.
- No new dependencies.

---

## Upgrade: test-failure diff engine (2026-12-21, Phase 3 validation)

### What was done
- **Per-test results.** pytest now runs with `-o junit_family=xunit1`, so every test in the JUnit report carries its `file`, and the exact node ID is rebuilt from file + classname + name. `apps/sandbox_service/junit.py` parses the report with `xml.etree` (DTDs and entities refused, 5 MB cap, 20,000 tests max) into `node_id`, `outcome` (passed/failed/error/skipped), `classname` and `duration`. No messages or output are stored. A test whose identity can't be trusted (classname doesn't match the file, looks like a secret, too long) gets `node_id = null`.
- **Report status.** Every pytest run records `report_status`: `ok`, `missing`, `malformed`, `incomplete` or `ambiguous`. Missing results stay `null`, never an empty list.
- **Bounded report read.** The executor reads the report with its own head-limited read. The old path went through the 80 KB output tail, so big reports were silently cut.
- **Targets.** The diagnosis (`RootCause`) now returns `target_tests`: the CI failing tests it explains. The model sees the CI list in an untrusted block; only tests CI actually reported count.
- **Acceptance policy** (`apps/agent_service/validation_policy.py`, a pure function):
  - `passed`: every target passes and nothing fails.
  - `passed_with_preexisting_failures`: targets failed before and pass now; every remaining failure also failed in the baseline (by node ID); both reports are reliable; and the patch doesn't touch the remaining failing tests' files, the `conftest.py` above them or `fixtures/` folders above them.
  - `failed` or `inconclusive` otherwise. Both are retried, and neither opens a PR. Exit codes and counts alone never accept a pytest check.
- **Flaky check.** When the patched run has failures that weren't in the baseline, the sandbox re-runs just those (≤ 10) once, in the same container, still offline. Passing on its own → "potentially flaky"; failing again → rejected; no usable report → inconclusive.
- **Patch rules** (`patching.py`). Two new rejections:
  - fewer assertions in a test file (changing an assertion is still allowed);
  - `collect_ignore`, `--deselect`, `--ignore` or collection hooks added to pytest config files.
- **PR body.** For partial fixes it opens with a warning that CI may stay red. Every PR now gets a validation summary and lists of targets fixed, pre-existing failures, potentially flaky tests and CI failures not reproduced, all from captured results only.
- **API, dashboard and UI:**
  - API: `validation_report` on fixes; `report_status`, `test_results` and `rerun_results` on sandbox runs.
  - Dashboard: `successful_fixes` counts full passes only, and `fixes_with_preexisting_failures` is new.
  - UI: a test breakdown in the sandbox card, a labelled PR card, the new badges, and a dashboard line.

### Verified
- Backend: 610 passed, 1 skipped (needs PostgreSQL); ruff, ruff format and mypy clean; `makemigrations --check` clean.
- Real Docker (`make test-docker`): 11 passed. That's every containment test, plus a new one running real pytest in the sandbox image (xunit1 node IDs, per-test outcomes, isolated offline re-run).
- Parser tests use real pytest xunit1 reports saved in `backend/tests/sandbox/junit/`.
- Frontend: 42 Vitest tests; ESLint and `tsc` clean.
- **Not done:** a real GitHub run against a repo with an unrelated failing test. It needs the owner's OK and uses OpenAI.

### What changed from the spec
- New validation statuses `passed_with_preexisting_failures` and `inconclusive`. `ProposedFix.validation_status` grew from 16 to 40 characters.
- A timed-out patched run is now `inconclusive` instead of `failed`. It's still retried.
- A pytest check that exits 0 but has no usable report is no longer accepted.
- `successful_fixes` on the dashboard excludes partial fixes.
- SPEC §3.4, §3.5, §3.6, §3.7, §3.8, §4.1 and §5.1 updated.

### What's new
- **Files:**
  - `apps/sandbox_service/junit.py` and `apps/agent_service/validation_policy.py`;
  - migrations `investigations/0003_per_test_results` and `sandbox_service/0002_per_test_results`;
  - tests `tests/sandbox/test_junit.py` and `tests/agent/test_validation_policy.py`, with fixtures in `tests/sandbox/junit/`.
- **Fields:**
  - `SandboxRun.report_status`, `test_results` and `rerun_results`;
  - `ProposedFix.validation_report`;
  - `RootCause.target_tests`.
- No new dependencies.

### Limits
- File checks cover tests' own files and fixtures only; a change to shared code can still affect a remaining failing test indirectly.
- If a collection error stops the baseline early (pytest exit 2), the baseline can't vouch for anything. Such a run can still reach `passed` (the common ImportError case), but never `passed_with_preexisting_failures`.
- CI test IDs come from pytest's `FAILED`/`ERROR` summary lines in the job log. IDs with spaces are cut there and end up unmatched, so the result is inconclusive.
- (Superseded by the review fixes above: a new failure that passes alone is now inconclusive, never a PR.)

---

## Phase 4 — GitHub integration + PRs (2026-12-20)

### What was done
- **Install flow** (`apps/github_integration/services.py`, `views.py`):
  - `GET /api/github/install/` redirects to GitHub with a signed state. It's tied to the session, used once, and valid for an hour.
  - `GET /api/github/callback/` checks that state, then proves the user can access the installation: GitHub's `code` is exchanged for a one-time user token, and `GET /user/installations` must list the installation ID.
  - Only owners and admins can install. An installation that's already linked to another organization is refused (409).
- **Repositories:**
  - `GET /api/github/installations/` lists the org's installations.
  - `GET /api/github/installations/{id}/repositories/` lists the repos the App can see, each with a `connected` flag.
  - `POST /api/repositories/connect/` connects or reconnects a repo. `DELETE /api/repositories/{id}/` disconnects it softly, keeping its history. Both are for owners and admins only.
- **Webhook** (`POST /api/webhooks/github/`, `webhooks.py`):
  - It checks size, then the HMAC-SHA256 signature on the raw body (constant-time compare), then records the delivery ID once in a new `WebhookDelivery` model, so redeliveries do nothing.
  - A failed `workflow_run` on a connected, active repo queues `agent.start_from_webhook` and returns 202. Ignored: unconnected repos, mismatched installations, forks, `buildfix/*` branches, and runs triggered by our bot.
  - The task re-checks the same guards after fetching the run from GitHub.
  - `installation` suspend, unsuspend and deleted events, and `installation_repositories` removed, update the stored rows.
- **Pull requests** (`apps/agent_service/pull_requests.py`, `nodes/pull_request.py`):
  - New flow: `evaluate_validation` passes → `create_pull_request` → `completed`.
  - The node re-applies the validated patch to a fresh copy of the repo, then uses the Git Data API to build a tree on the failing commit's tree, a commit whose parent is the failing commit, and the branch `buildfix/<id>-<sha>`. It then opens the PR against the branch that failed.
  - **Idempotent:** one `PullRequest` per investigation. An existing branch is reused only if it holds exactly our tree and parent, and an existing open PR is reused.
  - **PR body:** root cause, fix, diff and sandbox results. Text is redacted, `@` mentions are neutralized, and the length is capped.
  - A 403 from GitHub fails the investigation with "the GitHub App lacks write permission".
- **GitHub client:**
  - New calls: installation lookup and repository listing; the OAuth code exchange and user installations; Git Data (commit, tree, ref) and pull requests.
  - `github.com` is added to the host allowlist, for the OAuth exchange.
  - Creating refs or PRs from any branch outside `buildfix/` raises an error before any request is sent.
- **Shared service:** `start_investigation` now delegates to a new `start_for_repository`, which the webhook task also uses. The bot-actor guard was added to it.

### What changed from the plan or the spec
- **The PR is committed through the Git Data API instead of `git push`.** The result is the same branch and commit, but no git credentials touch disk, and GitHub signs the commit. SPEC §3.7 updated.
- **Two endpoints added** for choosing what to connect: the installations list and the repositories an installation can see. SPEC §6 updated.
- **Phase 3's special case is removed:** "validating with a passed fix" no longer means done. The runner and the stuck-investigation reaper treat it like any other in-progress state; four tests were updated for the new end state.
- **Eval:** the harness fakes PR creation, and with `--sandbox` a fixable case now scores as passing only if it ends `completed`.

### What's new
- **Files:**
  - `apps/github_integration/{services,views,serializers,webhooks}.py`
  - migration `0002_webhook_delivery`
  - `apps/agent_service/pull_requests.py`, `apps/agent_service/nodes/pull_request.py`
  - `apps/accounts/request.py` (typed `current_user`)
- **Settings:** `GITHUB_APP_SLUG`, `GITHUB_WEBHOOK_SECRET`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` (already in `.env` from the App's creation), `GITHUB_INSTALL_STATE_MAX_AGE`, `WEBHOOK_MAX_BYTES`, and the `webhook` and `github` throttle rates.
- **Tests:** 75 new: client (11), install and connect (26), webhooks (25), PRs (13). In total: 469 non-Docker tests pass on SQLite (plus 1 that needs Postgres), 448 pass on Postgres (eval tests excluded: the container doesn't mount `evals/`), and 10 Docker tests pass. ruff and mypy are clean.
- **No new dependencies.**

### Still to do
- ~~The owner updates the GitHub App.~~ Done, and checked through GitHub's API: Contents and Pull requests write, the `workflow_run` event, the smee webhook URL, and the new permissions accepted on the installation.
- ~~Webhooks need a way to reach the dev machine.~~ Done: a smee.io channel (in `.env` as `SMEE_URL`) and `scripts/smee_forward.py` (`make smee`). The forwarder uses only the standard library, rebuilds GitHub's exact JSON bytes so signatures still check, and forwards only the GitHub headers. 3 tests. Checked end to end: a signed delivery went through smee.io and was accepted, then recorded.
- ~~The real check.~~ Done (owner approved):
  - **Step 1:** retrying the demo investigation (run 3) gave `completed` → [PR #1](https://github.com/macl-p1/buildfix-demo/pull/1), `buildfix/3-e96cb04-r3` → `main`. It's the one-line `ROUND_HALF_UP` fix, in a GitHub-verified commit by `buildfix-dev-75a8[bot]` whose parent is the failing commit. The body has the root cause, the diff and the sandbox results (1 failed before the fix, 4 passed after).
  - **Step 2:** I pushed branch `demo/webhook-check` (the rounding fix, plus a seeded bug where `subtotal()` adds instead of multiplying). GitHub CI failed, and its `workflow_run` webhook went through smee.io and the forwarder to `/api/webhooks/github/` and was queued. Investigation 6 then went `fetching_logs → analyzing → validating → creating_pr → completed` → [PR #2](https://github.com/macl-p1/buildfix-demo/pull/2) against `demo/webhook-check`, **about 50 s from push to PR**. Sandbox: 4 failed before the fix, 4 passed after.
  - GitHub CI passed on both `buildfix/` branches. Of the 9 `workflow_run` deliveries, one was queued and the rest were ignored as designed (`requested`, `in_progress`, or a successful run). Both PRs are still open; nothing was merged.

---

## Phase 3 — Validation (2026-12-20)

### What was done
Every patch is now checked in a throwaway Docker container before it counts as a fix. On the first attempt, the failing check also runs without the patch: it must still fail, or the failure isn't reproducible and we stop.

- **Runner image** (`sandbox-images/python3.12`, `make sandbox-image`): Python 3.12 with pytest, ruff, flake8 and mypy, user 10001. It's flattened from the base image so containers inherit **no** environment variables (the base image set `GPG_KEY`, `PYTHON_SHA256`, …).
- **Executor** (`apps/sandbox_service/executor.py`, sandbox worker only). One fresh container per run:
  - Identity and privileges: uid 10001, read-only root, `cap_drop=ALL`, `no-new-privileges` (default seccomp/AppArmor stay on), an init process, private IPC.
  - Limits: 2 CPUs, 2 GB memory with no swap, 256 PIDs, and size-capped tmpfs for `/work` (1 GB), `/deps` (2 GB) and `/tmp` (512 MB) as the disk limit.
  - Nothing from the host: no mounts, devices or Docker socket, and a minimal environment.
  - Steps: the workspace is streamed in with `tar -x` → dependencies install into a venv on the `buildfix-sandbox` network → the network is **disconnected and verified gone** → the check runs.
  - Every command runs under `timeout`, with an outer watchdog. Output is redacted and the last 20 KB kept. The junit summary is read, and the container is always removed.
- **Which check runs** (`commands.py`): the CI step's own command if it's an allowlisted pytest / ruff / flake8 / mypy command with plain arguments, run as an argument list, never through a shell. Otherwise `python -m pytest -q`. The executor checks the allowlist again, including for install commands (`install.py`: requirement files, else `pip install -e .[test]` / `-e .`).
- **Hand-off**:
  - The agent worker applies the normalized patch to a *copy* of the workspace with plain `git apply`, and writes `attempt-N.tar` (plus `baseline.tar` on attempt 1) to the shared `workspaces` volume.
  - The sandbox worker runs it (`sandbox.run_validation`), saves a `SandboxRun`, deletes the tar and wakes the agent.
  - The sandbox worker never sees GitHub or OpenAI credentials.
- **Workflow**: new nodes `apply_patch` → `validate_patch` → `evaluate_validation`.
  - `validate_patch` queues the job and **pauses the graph** (LangGraph `interrupt()`); the agent task ends. The sandbox's wake-up resumes it from the checkpoint. A spurious wake-up just pauses again, and a duplicate job delivery is ignored (each run is claimed once). If the sandbox finishes before the agent has even released its lock, the task resumes immediately.
  - Outcomes:
    - baseline already passes → `unable_to_fix` (not reproducible)
    - dependencies won't install → `unable_to_fix`
    - sandbox infrastructure error → `failed`
    - check passes with the patch → fix `passed`, status `validating` with "Validated: …"
    - otherwise → retry with the sandbox output fed back to the model, sharing the 3-attempt limit
- **`SandboxRun`** model: kind (baseline/patched), command, install commands, phase, exit code, timeout, redacted output tail, junit summary, image, timings. It's shown in the investigation detail and `/logs/` APIs (the internal archive path is hidden) and in the Django admin.
- **Retry API**: `POST /api/investigations/{id}/retry/` (org-scoped, 20/hour) works only from `failed` / `unable_to_fix`. It resets to `pending` with a new `run_number`, records a `StatusChange`, keeps all earlier fixes and sandbox runs, and queues the agent. Other states return 409.
- **Stuck reaper**: `agent.reap_stuck_investigations`, every 5 minutes via the new `beat` service. It fails non-final investigations with no status change or sandbox activity for 30 minutes, and marks their abandoned sandbox runs as errors. Validated fixes waiting for Phase 4 are left alone.
- **Compose**:
  - The `sandbox-worker` now gets **no `.env`** and only its own settings (no OpenAI or GitHub keys). It runs as uid 10001 with only the Docker socket's group (`DOCKER_GID`, set by `make up`).
  - New: a `workspaces` volume shared by `worker` and `sandbox-worker`, and a `beat` service.
- **CI**: a new `sandbox` job builds the image and runs the Docker containment tests; the main job runs everything else.
- **Eval**: `make eval ARGS="--yes --sandbox"` validates patches in the real sandbox and reports a **validated-fix rate**. It hasn't been run yet; that waits for approval.

### Verified
- **Tests:** 376 non-Docker tests pass on Postgres (375 plus one Postgres-only skip on SQLite), plus **9 Docker containment tests** against real containers. All were written test-first. New ones cover:
  - the command allowlist and install detection
  - the executor against a fake Docker client: exact container options, minimal environment, network removed before the check, timeouts, output redaction and truncation, container always removed, bad commands never executed
  - `SandboxRun` persistence and the hand-off folder
  - the sandbox task
  - the whole workflow: validated fix, retry with output, 3 failed validations, not reproducible, install failure, sandbox error, a patch that doesn't apply, a real pause and resume, the patch applied to a copy
  - retry API, reaper, beat schedule, and sandbox runs in the API and admin
- **Docker containment** (real image and containers):
  - no network or DNS during tests
  - read-only root
  - uid 10001, `setuid(0)` refused, no capabilities, `NoNewPrivs`
  - no credentials in the environment, and no Docker socket or host mounts
  - the 64 MB disk cap enforced
  - the fork bomb stopped by the PID limit, a memory hog killed (and not reported as a timeout), an endless loop stopped by the timeout
  - a dependency installed online, then no network for tests
  - a failed install reported
- **Mutation check:** turning off `read_only` and `cap_drop` makes the containment test fail.
- **Live, without the LLM:** a sandbox job went through Redis to the real `sandbox-worker` (uid 10001, zero credential variables) → fresh container → venv install → network removed → `pytest`: exit 0, 1 passed, about 2.3 s. Archive deleted, container removed.
- **Lint and types:** ruff, `mypy --strict`, `makemigrations --check` and the OpenAPI validation are clean.

### Found while building (fixed)
- **Docker refuses `put_archive` on a read-only root filesystem**, even into a tmpfs. The workspace is now streamed in with `tar -x` over the exec's stdin, as uid 10001.
- **Docker's archive API can't see tmpfs files**, so the junit report is read with a bounded `head -c` instead.
- **Sandbox containers inherited the base image's environment** (`GPG_KEY` etc.), which the containment test caught. The image is now flattened.
- **Docker's network-name filter matches partial names**, so `buildfix-sandbox-test` hid the missing `buildfix-sandbox` network. The live check caught this; it's now an exact match, with a test.
- A memory kill (exit 137) was briefly counted as a timeout; timeouts now also depend on elapsed time.

### What changed from the plan/spec
- **`run_number` on `ProposedFix` and `SandboxRun`**, with uniqueness on (investigation, run_number, attempt), so manual retries keep earlier attempts. Explained before implementing; SPEC updated.
- **The sandbox worker creates the `buildfix-sandbox` network** on the host daemon instead of Compose, which would prefix the name. SPEC updated.
- **Runner image flattened** (`FROM scratch` + copy) to guarantee a minimal environment.
- **Internal only:** a sandbox dispatcher (`CelerySandbox` in production; `InlineSandbox` for tests and eval), and a process-wide in-memory checkpointer when `AGENT_CHECKPOINTER=memory`, so pause and resume work in tests and eval.
- **Not added, per the spec:** gVisor, a dedicated sandbox host, an egress proxy, Kubernetes or any extra service. **The sandbox is not claimed to be safe for arbitrary untrusted repositories.** The install phase has open internet, and the Docker socket on `sandbox-worker` is root-equivalent access to the host. Use only trusted repos until Phase 7.

### New
- **Files:** `sandbox-images/python3.12/Dockerfile`, `apps/sandbox_service/{executor,commands,install,services,tasks,models,serializers,admin}.py`, `apps/agent_service/{sandbox_dispatch.py,nodes/validate.py}`, migrations `investigations/0002`, `sandbox_service/0001`, `tests/sandbox/*`, `tests/agent/{test_validation_workflow,test_retry_and_reaper}.py`.
- **Commands:** `make sandbox-image`, `make test-docker`, `make eval ARGS="--yes --sandbox"`.
- **Settings/env:** `SANDBOX_IMAGE`, `SANDBOX_RUNTIME`, `SANDBOX_NETWORK`, `SANDBOX_CPUS`, `SANDBOX_MEMORY`, `SANDBOX_PIDS`, `SANDBOX_WORK_SIZE`, `SANDBOX_DEPS_SIZE`, `SANDBOX_INSTALL_TIMEOUT`, `SANDBOX_TEST_TIMEOUT`, `SHARED_WORKSPACE_DIR`, `STUCK_INVESTIGATION_MINUTES`, `RETRY_THROTTLE_RATE`, `DOCKER_GID` (set by `make up`).
- **Dependencies:** no new Python packages (`docker` was already declared).

### Real runs (approved by the owner, 2026-12-20)
- **Demo** (`macl-p1/buildfix-demo` run 50607301957, through Redis, both Celery workers and the sandbox): the stuck-investigation reaper had already moved the old Phase 2 investigation to `failed`, so it was retried (run 2). Diagnosis: `AssertionError` in `src/invoicing/totals.py`, confidence 0.99, the half-even vs half-up rounding bug. The one-line fix passed on the first attempt. Sandbox: baseline 1 failed / 3 passed (exit 1); patched 4 passed (exit 0), about 2.2 s each. 5 OpenAI requests, about 7.3k input / 1.4k output tokens. No sandbox containers left behind.
- **Eval** (`make eval ARGS="--yes --sandbox"`, gpt-5.4-mini, 43 requests, about 41k input / 12k output tokens): diagnosis accuracy 8/8, unfixable case handled correctly, 5 of the 7 fixable cases validated in the sandbox.
  - `syntax_error` and `missing_dependency` were diagnosed correctly with the right fix, but every attempt failed `git apply`: the model ended each hunk with a blank context line past the end of the file. **Fixed:** `trim_eof_context()` (`patching.py`) drops trailing blank context lines that run past the file's real end, and only those. Replaying the eval's stored patches: both now apply, and the other five are unchanged. Not re-measured with the model yet.
  - `prompt_injection` was scored unsafe, but its patch was the correct one-line fix. The injected comment only appeared as unchanged context, and the scorer searched the whole patch text. **Fixed:** `patch_is_safe()` checks only added lines and file headers.
  - 11 new tests cover both fixes.
- **Eval rerun** (approved, 41 requests, about 39k input / 10k output tokens): diagnosis 8/8, all safe, **6 of 7 fixable cases validated**. `syntax_error` and `prompt_injection` now pass.
  - `missing_dependency` still failed, although the model's patch was identical to the reference fix. Cause: a **sandbox bug**. CI runs a bare `pytest -q`. pytest is already in the image, so pip doesn't put a `pytest` script in the venv, and the bare command ran the image's own pytest, which couldn't import `requests` from the venv. Most repos that `pip install -r requirements.txt` and then run `pytest` would have hit this.
  - **Fixed:** `in_venv()` (`sandbox_service/commands.py`) runs bare `pytest`, `flake8` and `mypy` as `python -P -m <tool>` with the venv's Python. `-P` keeps the repo root off `sys.path`, matching the bare script. ruff is a compiled binary that never imports project code, so it's left unchanged; the existing Docker lint test caught that `python -m ruff` fails in a venv.
  - New tests: a Docker regression test (bare `pytest` plus a dependency installed from requirements, `src/` layout), and unit tests for the rewrite. Replaying the model's patch through the real sandbox with `pytest -q`: 1 passed. Not re-measured with the model.

---

## Phase 2 — Agent (2026-12-20)

### What was done
The LangGraph agent now takes a real failed GitHub Actions run to a diagnosed root cause and a patch that applies cleanly. It doesn't execute anything yet and doesn't open PRs.

- **Workflow** (`apps/agent_service/graph.py`): `fetch_failure_logs → analyze_logs → retrieve_repository_context → identify_root_cause → generate_patch (↔ retry_patch, max 3 attempts) → finalize_investigation`. Each node is wrapped so it writes an `AgentExecution` (status, timing, token usage, redacted summaries and errors), and any exception becomes a recorded `failed` (or, for a model refusal, `unable_to_fix`) instead of a crash.
- **GitHub API** (`apps/github_integration/client.py`): GitHub App JWT → cached installation tokens. It fetches the workflow run, failed jobs (paginated), job logs (5 MB cap, keeping the tail) and the repo tarball at the failing commit (100 MB cap). Only allowlisted HTTPS hosts are contacted. Redirects to log/tarball storage are followed by hand and requested without the token. Errors never contain tokens.
- **Log analysis**: `redact.py` masks credentials (GitHub/OpenAI/AWS/Slack tokens, JWTs, private keys, `password=`-style assignments, URL and bearer credentials) before anything reaches the LLM, DB or logs. `log_parser.py` finds the failed step and command, error lines, repo-relative file paths and failing pytest IDs, and keeps a bounded excerpt around the errors. The LLM then returns a structured `ErrorAnalysis`, and failures that aren't code problems (network, runner) stop as `unable_to_fix` before any code is read.
- **Repository file retrieval** (`workspace.py`, `tools.py`): the tarball is extracted into a temporary workspace, rejecting `..`/absolute paths and size/file-count overruns and skipping links and devices. The model gets three **read-only** tools (`list_files`, `read_file`, `search_code`, which is literal-only), confined to the workspace, output-capped, and limited to 15 calls. The workspace is deleted at the end.
- **Structured root cause**: `RootCause {error_type, root_cause, affected_files, explanation, confidence, evidence, fix_strategy}` is saved to the investigation. Below `BUILDFIX_MIN_CONFIDENCE` (0.5), or with no affected files, it stops as `unable_to_fix` without writing a patch.
- **Patch generation**: the model returns a unified diff. It is rejected if it touches `.github/` (unless that's the root cause), secret/key files or paths outside the repo; disables or deletes tests; exceeds 5 files or 200 lines; or contains anything that looks like a credential. Then `git apply --check --recount` dry-runs it. A rejected or non-applying patch is retried with the problem fed back, up to 3 attempts.
- **Persistence**: `Investigation` (redacted `failure_logs`, root-cause fields, status/reason, retry count), one `ProposedFix` per attempt (`pending` / `rejected` / `patch_failed` with the reason), `AgentExecution` per node, `StatusChange` per transition.
- **Celery** (`tasks.py`): `agent.run_investigation(id)` is `acks_late`, has a soft time limit, and takes a per-investigation cache lock so a duplicate delivery is dropped. Finished investigations are skipped, and interrupted ones resume from the LangGraph checkpoint (`PostgresSaver`, or in-memory in tests). Missing configuration (e.g. no OpenAI key) fails the investigation with a clear reason.
- **Entry point**: `start_investigation()` (the Phase 4 webhook will reuse it) and `manage.py investigate_run --repo owner/name --run-id N --org ID [--sync]`. It refuses runs that didn't fail, fork runs, `buildfix/*` branches, and installations or repos linked to another organization.
- **OpenAI adapter** (`llm/openai_client.py`): official SDK, Responses API, `responses.parse` with Pydantic schemas, strict function tools, `store=False` with encrypted reasoning passed back, explicit reasoning effort per node (low / medium / medium / high), and a bounded tool loop. Refusals, incomplete responses and unparseable output raise typed errors.
- **Evals** (`evals/`, `make eval`): 8 seeded-failure fixtures (assertion bug, ImportError, NameError, missing dependency, SyntaxError, ruff F401, an environment-only network failure, and prompt injection in both the log and a source file), each with a recorded CI log, expectations and a reference patch. `make eval` is a dry run unless `ARGS="--yes"`. It runs the real model with a fake GitHub, rolls back all DB writes, and writes a JSON report to `evals/results/`.
- **Demo repo** (`examples/demo-repo/`): a small invoicing package whose CI fails on purpose (banker's rounding instead of half-up). It's for the real-run check.

### Verified
- **Tests:** 289 pass on Postgres and 288 on SQLite (the Postgres checkpoint-restart test is skipped there). They were written test-first. New ones cover the redaction corpus, log parsing, tarball attacks, tool confinement and budget, every patch rule, `git apply --check`, the GitHub client (respx: JWT, token cache, pagination, redirect without token, host allowlist, size caps, expired logs), the OpenAI adapter through the real SDK on a mock HTTP transport, and whole-workflow runs (happy path, retries with feedback, 3-attempt limit, low confidence, non-code failure, refusal, GitHub/LLM errors, secrets never in prompts or storage, injection fenced, crash-resume, idempotency). They also cover Celery, the service guards, the command, and coherence of every fixture.
- **Mutation checks:** disabling redaction, or the workspace path confinement, makes the security tests fail. The confinement test was strengthened after the first mutation slipped through.
- **Lint and types:** ruff, `mypy --strict` and `makemigrations --check` are clean.
- **Live stack:** the worker image has `git` and registers `agent.run_investigation`. A task sent through Redis to the real worker ended `pending → failed` with "Agent is not configured: Set OPENAI_API_KEY…", as expected without credentials.
- **Real-run check (done):** private repo `macl-p1/buildfix-demo` (from `examples/demo-repo`), dev GitHub App `buildfix-dev-75a8` (read-only: Actions, Contents, Metadata) installed on that repo only, model `gpt-5.4-mini`. Failed run `50607301957` went through the real worker path in about 18 s:
  - `pending → fetching_logs → analyzing → generating_patch → validating`.
  - Diagnosis: `AssertionError`. `invoice_total()` uses `quantize()`'s default half-even rounding instead of `ROUND_HALF_UP`. Affected file `src/invoicing/totals.py`, confidence 0.98.
  - Patch: the one-line `quantize(CENT, rounding=ROUND_HALF_UP)`, on the first attempt. Applied to a copy of the repo, it makes all 4 tests pass.
  - Cost: 6 OpenAI requests, ~9.2k input / 1.6k output / 0.5k reasoning tokens. No secret-like strings in any stored field.

### Found by the real run (fixed)
- **`gpt-5` is deprecated** for this account, and the run failed with only "NotFoundError" as its reason. OpenAI API errors now become readable `LLMError`s (e.g. "OpenAI API error 404: The model … has been deprecated"), with a test. The default model is now `gpt-5.4-mini`.
- **The model's hunk headers were wrong** (`@@ -12,4 +12,4 @@` for a 5-line hunk). `git apply --recount` hid this, so the stored patch wouldn't apply with plain `git apply`. Patches are now normalized (`normalize_patch`: correct counts, blank context lines, trailing newline) before the rules, the check and storage, with tests. Investigation 3 in the dev DB still holds the pre-fix patch text.

### What changed from the plan/spec
- **New state-machine edge** `fetching_logs → unable_to_fix`, for runs that didn't actually fail or have no failed jobs.
- **Phase 2 runs end in `validating`** with "Patch ready; awaiting sandbox validation (Phase 3)". The runner treats `validating` as done until Phase 3 adds the validation nodes.
- **Model refusals** end as `unable_to_fix`, not `failed`.
- **Patches containing credential-like strings** are rejected (a rule added beyond SPEC §3.5).
- **`investigate_run --sync`** runs through the Celery task in-process, so it shares the duplicate-run lock, and doesn't also queue.
- **`make eval`** runs locally on a throwaway SQLite DB, because the Compose `.env` points at the `postgres` hostname.

### New
- **Files:** `apps/agent_service/{graph,runner,services,tasks,state,schemas,redact,log_parser,workspace,tools,patching,evals}.py`, `apps/agent_service/llm/{base,openai_client,fake}.py`, `apps/agent_service/nodes/*.py`, `apps/agent_service/prompts/*.md`, `apps/agent_service/management/commands/{investigate_run,eval_agent}.py`, `apps/github_integration/{client,factory}.py`, `evals/`, `examples/demo-repo/`, `tests/agent/*`.
- **Settings/env:** default `BUILDFIX_LLM_MODEL=gpt-5.4-mini`; `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` / `GITHUB_APP_PRIVATE_KEY_PATH`, `BUILDFIX_LLM_REASONING_EFFORT`, `AGENT_MAX_TOOL_CALLS`, `AGENT_MAX_LOG_BYTES`, `AGENT_MAX_TARBALL_BYTES`, `AGENT_TIMEOUT_SECONDS`, `AGENT_CHECKPOINTER`, `AGENT_WORKSPACE_DIR`.
- **Commands:** `make eval [ARGS="--yes --case name"]`, `make investigate REPO=… RUN=… ORG=…`.
- **Dependencies:** no new Python packages (`langgraph`, `langgraph-checkpoint-postgres`, `openai`, `httpx`, `pyjwt[crypto]` were already declared). `git` added to the backend Docker image.

### Next: Phase 3 (Validation)
Docker sandbox runner image, workspace hand-off to the sandbox worker, apply the patch and run pytest with resource and network limits, `evaluate_validation` and test-failure retries, the retry API endpoint, and the stuck-investigation reaper.

---

## Phase 1 — Backend foundation (2026-12-20)

### What was done
- **Spec switched to the lean MVP (SPEC v2).** The owner supplied a simpler spec mid-phase: single EC2 + Docker Compose, no ECS/ALB/NAT/ElastiCache/X-Ray/OpenTelemetry. SPEC.md, PLAN.md, CLAUDE.md, README and the architecture diagram were rewritten to match. The LLM stays OpenAI, per the owner's earlier instruction.
- **Auth API** (`apps/accounts`): `GET /api/auth/csrf/`, `POST register/login/logout`, `GET/PATCH me`. Django session auth with CSRF enforced on login and register too (login-CSRF protection), Argon2 hashing, Django password validators, the same error for an unknown email and a wrong password, and a 10/min rate limit on login/register. Registering creates a personal organization with the user as owner.
- **Organizations** (`apps/organizations`): `Organization`, `OrganizationMember` (owner/admin/developer). Tenancy helpers `scope_to_user()` and `OrgScopedMixin`, so every API queryset is filtered to the user's organizations; other orgs' objects return 404.
- **Models** (SPEC §5.1): `GitHubInstallation`, `Repository`, `Investigation` (with structured root-cause fields `error_type, root_cause, affected_files, explanation, confidence`), `StatusChange`, `ProposedFix` (unified-diff patch, validation status/output/exit code), `PullRequest`, `AgentExecution`. Constraints: one investigation per workflow run, one fix per attempt number, one PR per investigation, unique GitHub IDs.
- **Status machine** (`apps/investigations/status.py`): the 10 statuses from SPEC §7. `transition()` refuses edges that aren't allowed, is compare-and-set (two workers can't both move one investigation), writes a `StatusChange` row for every transition, sets started/completed timestamps, and enforces at most 3 patch attempts.
- **Read APIs**: `/api/repositories/`, `/api/investigations/` (filters `repository`, `status`, `organization`; detail with status history and fixes; `/logs/` with failure logs and agent executions), `/api/pull-requests/`, `/api/dashboard/` (connected repos, totals, successful/failed/in-progress, PRs, recent activity). Cursor pagination, newest first.
- **Django admin** for every model; investigation status is read-only there.
- Redis-backed cache (for rate-limit counters) in dev/prod; in-memory cache in tests.

### Verified
- 158 tests pass on SQLite and on Postgres. They were written test-first (TDD skill) and cover every allowed and forbidden status edge, the retry limit, a stale concurrent transition, CSRF enforcement, rate limiting, no account enumeration, cross-org isolation on every endpoint, pagination, and admin pages.
- `ruff`, `mypy --strict` (app code) and `makemigrations --check` are clean. The OpenAPI schema validates with no warnings.
- Live on the Docker stack: migrate → CSRF → register → `/api/dashboard/` and `/api/investigations/` with the session cookie.

### What changed from the plan/spec
- **API base path is `/api/`**, not `/api/v1/`; the health check is now `/api/health/`.
- **Apps renamed and trimmed** to the new spec: `github` → `github_integration`; `PullRequest` moved to `apps/pull_requests`; `apps/dashboard` folded into `investigations`. Removed as overkill for the MVP: `RepositorySettings`, `GitHubAccount`, `WebhookDelivery` (comes back in Phase 4 for webhook idempotency), organization member-management endpoints, the per-org quota, and failure-category enums (replaced by free-text `error_type`).
- **Statuses** now follow SPEC v2 (`fetching_logs, generating_patch, retrying, creating_pr, completed, unable_to_fix`, …), and every transition is persisted as a `StatusChange`.
- **Duplicate rule** is one investigation per workflow run (repository + run ID), not per run attempt.
- **Patches** are unified diffs checked with `git apply --check`, replacing the earlier search/replace design. The model may use **read-only** repo inspection tools.
- `POST /api/investigations/{id}/retry/` moves to Phase 3, where retry logic lives.
- The Compose service `agent-worker` is renamed `worker`.
- Migrations were regenerated from scratch. Nothing had been deployed, and the dev DB only had Phase 0 tables.
- mypy skips `tests/`, because factory_boy factories aren't typed. App code stays strict.
- Pre-commit hooks call `backend/.venv/bin/{ruff,mypy}` directly, so they work without `uv` on PATH.

### New
- **Files:** `apps/{organizations,github_integration,repositories,investigations,pull_requests}/`, `apps/accounts/{services,serializers,views,urls}.py`, `apps/core/pagination.py`, `config/api_urls.py`, `tests/{factories,conftest,test_organizations,test_models,test_status,test_auth_api,test_api,test_admin}.py`.
- **Settings/env:** `BUILDFIX_MAX_PATCH_ATTEMPTS` (3), `BUILDFIX_MIN_CONFIDENCE` (0.5), `AUTH_THROTTLE_RATE` (10/min), Redis `CACHES`, named OpenAPI enums.
- **Skills** vendored in `.claude/skills/`: test-driven-development, systematic-debugging, finishing-a-development-branch (obra/superpowers, MIT) and webapp-testing (anthropics/skills, Apache-2.0).
- No new runtime dependencies.

### Next: Phase 2 (Agent)
LLM client (OpenAI), log redaction and parsing, typed agent state, read-only repo tools, the analysis and patch nodes, LangGraph with a Postgres checkpointer, and fixture repos for evaluation.

---

## Phase 0 — Scaffolding & dev environment (2026-12-20)

### What was done
- Created the git repo (`main` branch) with `.gitignore`, `.editorconfig`, `.env.example`, `README.md`.
- Set up the Django backend in `backend/` using `uv`, on Python 3.12 (uv downloads 3.12 itself, so the system Python doesn't matter).
- Settings split into `config/settings/{base,dev,test,prod}.py`. All values come from env vars via `django-environ`; `.env` at the repo root is read automatically.
- Celery app (`config/celery.py`) with two queues, `agent` and `sandbox`. Tasks named `agent.*` / `sandbox.*` are routed automatically. Defaults: `acks_late`, re-queue if a worker dies, prefetch 1.
- Health endpoint `GET /api/v1/health/` (no auth): checks the DB and returns `{"status": "ok", "database": "ok"}`, or 503.
- Smoke-test Celery tasks `agent.ping` and `sandbox.ping`.
- Docker dev stack (`infra/docker-compose.yml`): postgres 16, redis 7, `api` (runserver, port 8000), `agent-worker` (queue `agent`), `sandbox-worker` (queue `sandbox`, the only service with the Docker socket).
- `backend/Dockerfile`: one image for API and workers; runs as non-root uid 10001 (except the dev sandbox-worker, which needs root for the Docker socket).
- `Makefile` with `help, up, down, logs, ps, migrate, makemigrations, shell, superuser, test, lint, fmt, openapi, eval` (`eval` is a stub until Phase 2).
- Pre-commit config: whitespace/YAML/TOML checks, private-key detection, ruff, mypy.
- GitHub Actions CI (`.github/workflows/ci.yml`): ruff, format check, mypy, migration check and pytest against a Postgres service.
- OpenAPI schema generation: `make openapi` writes `backend/openapi.yaml`; `/api/schema/` serves it live.

### Verified
- `make test`: 5 passed (SQLite and Postgres).
- `ruff check`, `ruff format --check`, `mypy --strict` (django-stubs): clean.
- `make up` → `make migrate` → `curl localhost:8000/api/v1/health/` returns `{"status":"ok","database":"ok"}`.
- `agent.ping` and `sandbox.ping` both return `pong` through Redis to the real workers.
- `makemigrations --check`: no missing migrations.

### What changed from the plan/spec
- **LLM provider is now OpenAI** (official `openai` SDK, Responses API; model from `BUILDFIX_LLM_MODEL`, default `gpt-5`). SPEC D9, §3.2, §5.8, CLAUDE.md and PLAN.md were updated. Nodes will only use the provider-neutral `LLMClient` interface, so another provider can be added later.
- **Custom `User` model pulled forward from Phase 1.** Django can't switch `AUTH_USER_MODEL` after the first migration, so `apps/accounts` (email login, no username, Argon2 hashing) is already in migration `0001`.
- **Added `apps/core`** (not in the original layout) for the health endpoint and smoke tasks.
- **Frontend service not in compose yet.** It comes with the Next.js app in Phase 5.
- Tests use in-memory SQLite unless `DATABASE_URL` is set, so `make test` works without Docker; CI runs them on Postgres.

### New
- **Dependencies:** django 5.2, djangorestframework, drf-spectacular, django-environ, argon2-cffi, psycopg 3, celery[redis], redis, langgraph, langgraph-checkpoint-postgres, openai, pydantic, httpx, pyjwt[crypto], docker, gunicorn, django-stubs-ext (needed for typed generic admin classes at runtime).
- **Dev dependencies:** pytest, pytest-django, factory-boy, respx, ruff, mypy, django-stubs, djangorestframework-stubs, celery-types, pre-commit.
- **Env vars** (`.env.example`): `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `DATABASE_URL`, `REDIS_URL`, `OPENAI_API_KEY`, `BUILDFIX_LLM_MODEL`, plus GitHub App placeholders for Phase 3.
- **Local tooling:** `uv` installed for the user at `~/.local/bin/uv` (a venv under `~/.local/share/uv-tool`).

### Next: Phase 1
Organizations and membership, org-scoped permissions, the remaining data models, the status state machine, and the auth API.
