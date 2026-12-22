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

App permissions (least privilege): Actions read, Contents read/write, Pull requests read/write, Workflows read/write, Metadata read. Workflows is needed only when a validated patch changes a file under `.github/workflows/` (GitHub refuses those writes without it); the token for such a PR is the only one that carries it. **Workflow changes are off by default** (`BUILDFIX_ALLOW_WORKFLOW_CHANGES=false`): the patch rules and the PR step both refuse them, because a pushed workflow change runs with the repository's secrets before anyone reviews the PR (audit_1 H3). Pushes with the App's token also trigger the repository's `on: push` workflows on `buildfix/…` branches, so repositories should exclude `buildfix/**` from push triggers and rely on `pull_request` workflows. Granting it means a reviewed BuildFix PR can change CI that runs with the repository's secrets, so the PR still needs human review before merge. Events: `workflow_run`, `installation`, `installation_repositories`.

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

The diagnosis also lists `target_tests`: the CI failing tests (as parsed from the job log) that this root cause explains and the fix must make pass. Only tests CI actually reported count; anything else the model names is ignored. Validation judges the patch against these targets (§3.6).

**Waiting for the daily limit.** A failed run refused *only* because the organization's daily limit is reached (from a webhook or from polling) is recorded as a `WaitingRun` (repository, run, workflow, branch, commit, reason). The dashboard shows these runs under "Daily limit reached". Every 5 minutes `agent.start_waiting_runs` starts them, oldest first, through the normal start path, so the limit, the one-investigation-per-repository rule and the pause switch still apply. A row disappears once its investigation starts, when the run no longer qualifies (a fork, not failed, a bot run, gone from GitHub), or after 7 days. Waiting runs aren't investigations and don't count toward the limit. Other refusals (paused, allowlist, a busy repository) aren't recorded.

**Missed webhooks.** Every 5 minutes (`agent.poll_missed_failures`, `BUILDFIX_POLL_MISSED_RUNS`), BuildFix lists each connected repository's completed runs from the last `BUILDFIX_MISSED_RUN_LOOKBACK_MINUTES` (60) and starts any failed or timed-out run that has no investigation, through the normal start path (forks, bot runs and BuildFix branches skipped; intake gate).

### 3.5 Patch generation
- The model returns **find/replace edits** (`edits`: path, exact text to find, replacement; empty find creates a file). BuildFix applies them to copies of the files and builds the unified diff itself with `difflib` (`agent_service/edits.py`); an edit whose text isn't found, or appears more than once, goes back as feedback. A raw unified diff is still accepted when no edits are given. Every rule below applies to the diff BuildFix builds.
- Unified diff limited to relevant files; no unnecessary refactoring.
- A patch whose every file is a test file and that edits a failing test itself is refused (it would make CI agree with the code), unless `BUILDFIX_ALLOW_TEST_ONLY_FIXES` is on.
- No changes to CI configuration (`.github/**`) unless the root cause is in it.
- Rejected before running: paths outside the repo, secrets/key files, changes that disable or weaken tests (`skip`, `xfail`, `importorskip`, `skipTest`, `pytest.exit`, `__test__ = False`, deleted test files or functions, fewer assertions in a test file), code that can rewrite pytest's results (any added `def pytest_…` hook or `@hookimpl`, any added `pytest_plugins`, and, from any `.py` file, any mention of `_pytest`, `pytest.Function/Item/Class/Module/Package/Session/Config/CallInfo`, `runtest`, `TestReport`, `unittest.TestCase.run`/`TestResult`, `sys.modules[`, `atexit`, `junit` or `buildfix_canary`; files named `buildfix_canary*`; audit_2 H1), changes to test collection or selection in pytest config files (`collect_ignore`, `addopts`, `testpaths`, `python_files`, `norecursedirs`, `-p`, `-x`, `--maxfail`, `-k`, `-m`, `--deselect`, `--ignore`, …), more than 5 files or 200 changed lines. Only added lines are checked, so existing configuration is left alone.
- The patch must apply cleanly (`git apply --check`) in the temporary workspace before any test runs.

### 3.6 Sandbox validation
**Reproduce first.** Right after gathering repository context, BuildFix runs the failing check in the sandbox (the run's baseline) before any diagnosis. If it passes or dependencies won't install, the run ends `unable_to_fix` before any tokens go to a patch. So it does when **no test could run** because a module outside the repository is missing (every result is a collection error and every `No module named …` names a module that is neither a top-level folder/file nor under `src/`): the reason names the missing test dependency. A missing module the repository itself should provide, like a broken rename, still goes to diagnosis; but when the missing module is exactly the repository's own top-level package under `src/` (it isn't installed), the run also stops, saying so. It stops too when pytest **couldn't run any test** at all: exit 4 (bad arguments or configuration, such as a path that doesn't exist) or 5 (nothing collected) with no test results; the reason quotes pytest's own last error line, redacted. Before the baseline, a failing CI step that clearly isn't a Python check (not an allowed check, no failing tests in the log, no Python tool such as pytest, tox, uv or make in its command) ends the run `unable_to_fix` without using the sandbox. Otherwise its redacted output goes to the root-cause and patch steps in a `<sandbox_run>` block, and validation reuses it as the baseline. The model never runs anything itself.

Steps: apply the patch → install permitted dependencies (`requirements*.txt` if any, then the project editable when it has a `[project]` table or `setup.py`, with its `[test]` extra and its PEP 735 dependency group named `tests`, `test` or `testing` when it has them; a group needs pip 25.1, so pip is first upgraded inside the venv through the PyPI-only proxy; the executor allows exactly these command forms) → run the failing check (the CI step's command if it's an allowlisted pytest/ruff/flake8/mypy command, otherwise `python -m pytest -q`; bare `pytest`/`flake8`/`mypy` run as `python -P -m <tool>` so they use the venv's interpreter) → capture stdout/stderr and exit code → decide pass/fail.

**CI env pass-through.** The check step also gets the plain `env:` values of the failing workflow, so a fix made in CI configuration (for example setting `INVOICE_CURRENCY` in `ci.yml`) can be validated. The agent worker reads them (`sandbox_service/ci_env.py`) from each side of the patch: the baseline uses the original workflow, the patched run the patched one. The workflow is found by its `name:` (or its path when it has none) and must match exactly one file. Only workflow-level `env:` and, when the workflow has exactly one job, that job's `env:` are used. Step-level env, `$GITHUB_ENV` writes and matrices are not replicated. Never passed: any value containing a `${{ … }}` expression (secrets, tokens, matrix values), non-scalar values, values over 4096 characters or containing NUL, names outside `[A-Za-z_][A-Za-z0-9_]*`, and names that change how Python, pip, uv, the shell, git, TLS, Docker or the network behave or that GitHub/BuildFix reserve (`PATH`, `HOME`, `TMPDIR`, `LD_*`, `PYTHON*`, `PIP_*`, `UV_*`, `GIT_*`, `SSL_*`, `*_PROXY` in any case, `GITHUB_*`, `ACTIONS_*`, `RUNNER_*`, `BUILDFIX_*`, and similar). At most 50 variables. Workflow files are read with a YAML loader that refuses aliases and custom tags, skipping symlinks and files over 256 KB. The env is stored on `SandboxRun.ci_env`, sent in the job claim, and checked strictly again by the runner and the executor (`sandbox_service/env_policy.py`, standard library only), which refuse the job if anything is unsafe. It applies to the test step and its re-runs only, never to install, upload or probes, and the sandbox's own environment is applied on top, so it can't be overridden.

**Working directory.** The check runs where CI ran it: the failing step's `working-directory`, else the job's, else the workflow's `defaults.run.working-directory` (`ci_env.ci_workdir`). The step is the one whose `run:` starts with the log's "Run …" line; when no step, or steps that disagree, match, or the workflow can't be identified, the check runs at the repository root. The value is read from the original checkout (a patch can't move it), normalized (`./tests/` → `tests`), and used only if it is a plain relative path (parts of `[A-Za-z0-9_][A-Za-z0-9._-]*`, no `..`, at most 200 characters, no `${{ … }}`) naming a real directory with no symlink on the way. It is stored on `SandboxRun.check_workdir`, sent in the job claim as `workdir`, and checked again by the runner and the executor (`env_policy.check_workdir`), which refuse the job otherwise. Only the check runs in `/work/<dir>`: install, upload, probes and the isolated re-run stay at `/work`, because pytest names tests relative to its rootdir (normally the repository root). A rootdir elsewhere makes the re-run find nothing, which is `inconclusive`, never a pass.

On the first attempt the same check also runs **without** the patch (baseline). If the baseline already passes, the failure isn't reproducible in the sandbox, and the investigation ends as `unable_to_fix` rather than "fixing" an environment problem.

**Test-failure diff.** pytest runs with `--junitxml` and `-o junit_family=xunit1`, so each test's `file` is in the report and its exact node ID can be rebuilt from file, classname and name (for a test class inherited or imported from another test file, where `file` names the method's own module, from classname alone: the module is everything before its first capitalized part). The report is parsed with a real XML parser (UTF-8 only; DTDs and entities refused; 5 MB cap). **Control test (audit_2 H1):** every pytest run also loads `-p buildfix_canary` from the sandbox image, which adds one `xfail(strict=True)` test first in the run. It is taken out of the per-test results and stored as `SandboxRun.canary`. An honest run reports it as xfailed (`skipped`). If it comes out `passed`, `failed` or `error`, or is missing, from the patched run, the code changed how pytest runs or reports tests, and the verdict is `inconclusive`. Each `SandboxRun` stores per-test results (`node_id`, `outcome` passed/failed/error/skipped, `classname`, `duration`; no messages or output) and a `report_status`: `ok`, `missing`, `malformed`, `incomplete` (truncated or too many tests) or `ambiguous` (duplicate identities). Missing results are stored as null, never as an empty suite. `evaluate_validation` (in `agent_service/validation_policy.py`) then compares the baseline and patched runs test by test:

| Result | When |
|---|---|
| `passed` | The patched report is usable and complete; every target failed or errored in the baseline and passes with the patch (a module target: the module failed to collect in CI and the baseline, and with the patch every one of its tests runs; they all pass, or some pass and the rest are skipped by the project's own conditions. Skips are accepted only when at least one test in the module passes, none fail, and the patch changes neither that test file, a `conftest.py` above it, a `fixtures/` folder above it, nor `pytest.ini`, `tox.ini` or `setup.cfg`. The skipped tests are listed in the PR and on the dashboard. A single claimed target that failed in the baseline and ends **skipped** with the patch counts as fixed under the same conditions, provided the patch also **deletes or renames no files** (so it can't trigger an `importorskip`-style skip indirectly); it is listed the same way. If **every** fixed target got there by skipping, the verdict is `passed_with_preexisting_failures`, never `passed`; the report says `targets_only_skipped`, and the PR title ends "(tests skipped, not verified)" (audit_2 M1, option a); every test that ran in the baseline still runs; nothing fails. `basis = "targets"`. |
| `passed` (no targets) | Only when CI's log names no failing tests at all, the baseline is readable (not timed out, report `ok`) and shows at least one failing test, and the whole patched suite passes. `basis = "whole_check"`, stated in the PR. If CI named failing tests but the diagnosis claimed none, the result is `inconclusive`. |
| `passed_with_preexisting_failures` | Tests still fail, but: the targets are reproduced and fixed as above (A, B); every test still failing also failed in the baseline **the same way**: same node ID, outcome (failed/error), failure kind (call/setup/teardown/collection) and exception type (C, D, M1); no test disappeared; both reports are complete (no collection errors, timeouts, or exit codes other than 0/1) (E); and the patch doesn't touch the remaining failing tests' files, the `conftest.py` files above them, or `fixtures/` folders above them (F). A claimed target may itself be one of the remaining failures when it fails exactly as in the baseline (same outcome, failure kind and a known exception type), the patch doesn't touch its file, conftest or fixtures, and at least one other target is fixed; it is reported as `targets_not_fixed` ("Failures the fix leaves as they were", likely environment-dependent). |
| `failed` | A target still fails, errors, is skipped or doesn't run although it ran in the baseline; a test that ran in the baseline no longer runs, or fewer tests run; a test fails that passed before (confirmed on re-run); a pre-existing failure now fails differently; the patch touches a remaining failing test (F); dependencies don't install. Retried with the reason as feedback. |
| `inconclusive` | Timeout, missing/malformed/incomplete report, collection errors in the patched run, unexpected exit code, a failing test with no stable identity, an unreadable baseline (including one from before per-test results existed), a target not reproduced in the baseline, a target that can't be matched in either run, ambiguous CI↔sandbox matching, no targets while CI reported failing tests, an unreliable re-run, **a target that passed with the patch but not when re-run on its own** (the sandbox re-runs baseline failures that now pass, after new failures, within the same 10-test budget), or **a new failure that passes when re-run on its own** (flaky or an order-dependent regression: we can't tell which). Also retried; never opens a PR. |

Each failing test also stores a small fingerprint: failure kind and exception type, read from the traceback's last line. No messages or stack traces are kept.

CI node IDs are matched to sandbox node IDs exactly, or by a whole-path suffix when **every** suffix match uses the same folder offset (CI may run pytest from another folder). It's ambiguous when there's more than one candidate, when exact and suffix matches are mixed, when different tests need different offsets, or when the sandbox also has tests in the CI path's own top folder. CI failures that pass in the sandbox baseline, or aren't found there, are always reported as not reproduced (environment-dependent). CI's module-level `ERROR path.py` lines (collection errors) are parsed as module targets.

The baseline runs with the first attempt that reaches the sandbox (normally attempt 1). It runs again if the run has none, or only a stale pytest baseline stored before per-test results existed (`report_status` empty); a stale baseline is never used as evidence.

**Flaky check.** When the patched run has failures that weren't in the baseline, the sandbox re-runs only those tests (at most 10), once, in the same container: same patched files, same dependencies, still offline, and the CI command's configuration options (`-c`/`--config-file`, `--rootdir`, `-p`, `-o`, `--import-mode`), with only the test selection swapped. A test that fails again rejects the patch. One that passes on its own is reported as *potentially flaky* and makes the result `inconclusive`, with no PR. A re-run without a usable report is also inconclusive. More than 10 new failures are not re-run and reject the patch.

File checks cover only the tests' own files and fixtures: a change to shared production code can still affect them indirectly (the fingerprint check catches a changed failure, not every effect). The PR says so: "The PR does not modify the remaining failing tests or their associated fixtures. Changes to shared production code may still affect them." Lint and type checks (ruff, flake8, mypy) have no per-test report and keep the exit-code rule.

Implementation (Phase 3; dispatch changed in Phase 6.3): one fresh container per run, created with the Docker SDK by sandbox-runner. The patched workspace arrives as a verified tarball downloaded through a signed URL (see the job API below) and is copied into a size-capped tmpfs (`/work`). Dependencies go into a venv on another size-capped tmpfs (`/deps`) while the container is on the sandbox network; the network is then disconnected before the check runs. Each phase runs under `timeout`, with an outer watchdog. The runner image is flattened so containers inherit no environment variables from the base image.

**Install-phase network (security hardening, 2026-12-21).** `buildfix-sandbox` is a Docker `internal` network created by Compose: no route to the host (published ports included), other Docker networks, instance metadata, private ranges, the internet, or external DNS (verified by the `docker` escape test from an install-phase container). Its only other member is `sandbox-proxy` (`sandbox-images/egress-proxy`), which also sits on a separate egress network and forwards only HTTPS `CONNECT` to `pypi.org` / `files.pythonhosted.org` on 443. It refuses plain HTTP, IP literals (including short forms like `127.1`), other ports and hosts; it resolves the name once and refuses if *any* answer is non-global (private, loopback, link-local/metadata, CGNAT, NAT64, 6to4, mapped IPv4…), then connects to that validated address, so DNS rebinding can't redirect it. Pip gets `HTTPS_PROXY` and `PIP_INDEX_URL` only during install; TLS is end to end. The network must also have an **isolated gateway** (`com.docker.network.bridge.gateway_mode_ipv4/ipv6=isolated`). `internal` alone still gives the host an address on the network, so services listening on the host would be reachable (Phase 6.3 S0 finding F1). The proxy's address is pinned in the runner's `/etc/hosts` (`extra_hosts`), looked up from the one container with that name or alias on the sandbox network and checked against the network's subnet. Docker's embedded DNS doesn't work under gVisor (F2). After the disconnect, a probe inside the container (the image's own `python -I -S`, so nothing installed into the venv loads) must fail to reach the proxy and print an exact marker; anything else refuses the check (F3). Under gVisor the interface stays visible after a disconnect, so Docker's view alone isn't proof. The executor fails closed: it refuses to run if the network is missing, not `internal` or not gateway-isolated (it never creates one), if `SANDBOX_PROXY` is unset or isn't exactly one container on that network, if the proxy can't be reached from inside the container before a `pip` step, if the network can't be proven gone before the check, or if `SANDBOX_REQUIRED_RUNTIME` (e.g. `runsc`) isn't the configured, registered runtime. `make test-docker-runsc` runs the Docker suite with runner containers under gVisor. Requirements files that pull from git or other indexes don't install.

**Job API (Phase 6.3; the only sandbox path since S5).** `/api/internal/sandbox/claim/`, `heartbeat/`, `result/` and `archive/` let `sandbox-runner` (in dev a Compose service; in production on its own host) pull runs over HTTP(S). There is no `sandbox` Celery queue: the agent's queued `SandboxRun` rows are the hand-off (`RunnerSandbox.submit` sends nothing), and the agent is woken when an attempt's last result arrives. A beat task (`agent.release_expired_sandbox_leases`, every minute) releases the leases of runners that stopped heartbeating, even when no runner is claiming. The endpoints sit outside the public OpenAPI schema, and accept only a runner key (`Authorization: Bearer <key_id>.<secret>`; 256-bit secret, only its SHA-256 stored, constant-time compare, revocable with `manage.py runner_key`); sessions and CSRF play no part. A claim locks the next run with `SELECT … FOR UPDATE SKIP LOCKED`: oldest first, and a patched run never while its attempt's baseline is queued or running. It returns exactly today's job fields (`check`, `install`, `label`, `known_failures` computed app-side by `baseline_failures()`), the archive's SHA-256 and size, and a single-use lease (only its hash stored) valid `SANDBOX_LEASE_SECONDS`. Heartbeats extend it, never past the run's overall time limit. Each key holds at most `SANDBOX_RUNNER_CONCURRENCY` leases. An expired lease puts the run back in the queue once; the second time it ends as `error: sandbox host lost` and the agent is woken (never a pass). A run whose archive is missing ends as a setup error, as today. `result/` takes `{run_id, lease, result}` once, only from the key holding an unexpired lease (wrong run, key or lease, or a replay → 409; late → 410). The result is untrusted input and is checked strictly (`result_schema.py`): exact keys and types, size caps matching the executor (output, error, at most 20 000 tests, 8 MB body), known phases, outcomes and statuses, `test_results` present exactly when the report is `ok`, unique node IDs the JUnit parser could have built, re-run IDs that pass `safe_node_id`. Anything off is rejected whole (400/413) and the run keeps its lease. Free text is redacted again. A valid result is saved with `services._save` (the same code the in-process test/eval path uses), the lease is used up, the archive deleted, and the agent woken once the attempt's runs are all done. **Archive hand-off (S3).** The claim also returns `archive_url`, `archive_sha256` and `archive_size_bytes`; the URL is minted only after a valid claim, for that run's archive only, and is never logged or stored. Storage sits behind `handoff.get_storage()` (views never touch boto3). `local` (dev): the URL is `/api/internal/sandbox/archive/?t=<token>`, a token signed with a purpose-specific salt and bound to the run, archive name, digest, size and the key holding the lease. It works for at most `SANDBOX_ARCHIVE_URL_SECONDS` (≤ 600) and only while that key's lease is live (it dies with the result, lease expiry, re-claim or key revocation). The view hashes the file into a private copy and serves only that copy, so the bytes sent are the bytes checked; a file changed after the claim gets 409. `s3` (production): uploads carry an S3-verified SHA-256 checksum and SSE-KMS; the claim's digest and size come from that checksum; the presigned GET (SigV4, 10 minutes) is pinned to the object **version**, so overwriting the key can't change what the URL returns; the bucket must be versioned and delete removes every version. The runner holds no storage credentials. Its downloader (`archive_download.py`, stdlib only) accepts only allowlisted origins (no user info or fragment), never follows redirects or uses environment proxies, refuses a claimed size over its own cap before any request, stops reading one byte past the claimed size, and returns the bytes only if size and SHA-256 match; nothing is extracted before that. Archives over `SANDBOX_ARCHIVE_MAX_BYTES` (4× the tarball cap) are never handed out. **sandbox-runner (S4).** `backend/sandbox_runner/` (`python -m sandbox_runner`) is a standalone process for the sandbox host. It has no database, cache, Celery or app settings: its own `sandbox_runner/settings.py` holds only the sandbox limits, and the `config` package (which loads Celery) is never imported. Its only secret is the runner key (`BUILDFIX_RUNNER_KEY_FILE`, mode 0600, or `BUILDFIX_RUNNER_KEY`). It refuses to start (exit 2, naming variables, never values) if the environment holds database, Redis/Celery, OpenAI/Anthropic, GitHub, Django, AWS or Smee settings, or anything named like a secret, and requires an `https` API (http only with `BUILDFIX_RUNNER_ALLOW_HTTP=1` in dev). At startup it runs the executor's preflight (exit 3 on failure) and removes leftover `buildfix.sandbox=1` containers. For each job it heartbeats the lease, downloads and verifies the archive (a bad archive is reported as a setup error and never run), runs the **unchanged `DockerExecutor`**, and posts the result, retrying transient failures for up to `BUILDFIX_RUNNER_POST_RETRY_SECONDS`. If the lease is lost, it stops the job's containers and posts nothing. It claims only while fewer than `BUILDFIX_RUNNER_CONCURRENCY` jobs run, backs off exponentially on API errors, never follows redirects, and on SIGTERM finishes running jobs before exiting. On SIGTERM it kills its job containers at once and hands their runs back through `release/` (lease-checked like heartbeats; the claim isn't spent; nothing is posted for them). Revoking a key (`runner_key revoke`) hands back every lease it holds the same way, and a runner whose key is rejected stops the job it was running. Outside dev http mode it refuses to start unless `SANDBOX_RUNTIME` and `SANDBOX_REQUIRED_RUNTIME` are `runsc`. Production settings refuse to start unless archive storage is `s3` with a bucket and a KMS key; signed `?t=` tokens are redacted from request logs. Its Docker healthcheck (`python -m sandbox_runner --health`) reads a health file the loop and every successful API call stamp: unhealthy if the loop stalls (210 s by default) or the API hasn't answered for 300 s. Logs carry run IDs and labels only.

**Runner privileges.** sandbox-runner holds the Docker socket, so it gets no app secrets: no `.env`, no database, Redis, OpenAI, GitHub, Django or AWS settings (it refuses to start if any are set), only its runner key (`.runner.env` in dev, created by `make runner-key`). It has no database access at all: results reach the database only through the job API, which sets `RESULT_FIELDS` and nothing else. (Phase 6 security hardening gave the old Celery sandbox worker a restricted PostgreSQL role; that role was retired with the worker in Phase 6.3 S5.)

**Sandbox host (Phase 6.3 S7).** In production the runner runs on its own Ubuntu 24.04 host, set up by `infra/host/sandbox/setup.sh`, which is idempotent.
- **Runtime:** Docker ≥ 28, with gVisor `runsc` from a pinned, SHA-512-checked release. `runc` stays the default for the runner and proxy; the runner requires `runsc` for sandbox containers.
- **Firewall:** a `DOCKER-USER`/`INPUT` firewall re-applied after every Docker start. From any Docker bridge it drops instance metadata, link-local, RFC 1918, CGNAT, the VPC CIDR, the host itself and all IPv6, allowing only DNS to the VPC resolvers. It never ACCEPTs. The runner unit won't start without it.
- **Resource cap:** a `buildfix-sandbox.slice` (`SANDBOX_CGROUP_PARENT`) caps all runs together.
- **Cleanup:** a 10-minute sweep removes stale `buildfix.sandbox=1` containers.
- **Compose:** `infra/docker-compose.sandbox.yml` runs only the proxy and the runner, with `restart: "no"`: systemd restarts them, after the firewall, and the start script refuses to run unless the `DOCKER-USER → BUILDFIX-FWD` jump exists. Images come from ECR by digest. The runner key is read from SSM at start into a root-only file; nothing else secret exists on the host.
- **Acceptance:** `make sandbox-host-check`, run on the host, is the containment suite.

Requirements:
- Runs in throwaway Docker containers, separate from the Django app. Only sandbox-runner talks to Docker.
- No application secrets, GitHub keys/tokens or LLM keys (BuildFix's or users') inside the sandbox.
- Non-root user, `--cap-drop=ALL`, `no-new-privileges`, no privileged containers, no host-sensitive mounts (only the temp workspace).
- CPU, memory, PID, disk and wall-clock limits.
- Restricted network: dependency install only, through the PyPI-only egress proxy on an internal network; the container is disconnected from all networks before tests run.
- Disk limit: `/work`, `/deps` and `/tmp` are size-capped tmpfs mounts on a read-only root filesystem.
- Workspaces are deleted afterwards.
- Docker alone is not a complete security boundary. In production (Phase 6) the sandbox runs on a **dedicated host with no application secrets**, under gVisor, with metadata, internal networks and (before the beta) non-PyPI egress blocked; see §8. Per-job microVMs and a Docker socket proxy are Phase 7.
- **The Docker socket is root-equivalent access to its host.** Only sandbox-runner mounts it; the API, agent worker and beat never do. Treat the runner's host as privileged. Until execution moves to a dedicated hardened host, run only repositories you trust (your own, or a demo repo).

### 3.7 Pull requests
On success: create branch `buildfix/<investigation-id>-<short-sha>` (plus `-r<n>` on manual retries), commit, and open a PR with the failure summary, root cause, fix explanation and test results. Never auto-merge, never push to existing branches.

**How (Phase 4):** the commit is built with GitHub's Git Data API on top of the failing commit:
1. Create a tree with the patched files.
2. Create a commit whose parent is the failing commit.
3. Create the ref, then the PR.

Nothing is pushed with git, and no token is written to disk. The PR's base is the branch that failed. It's idempotent: there's one `PullRequest` per investigation, and an existing `buildfix/` branch is reused only if it holds exactly our tree on top of the failing commit. The client refuses to create refs or PRs from any branch outside `buildfix/`. Model-written text in the PR body is redacted, `@`-mentions are neutralized, and the body is capped. A 403 from GitHub fails the investigation with "the GitHub App lacks write permission".

When validation is `passed_with_preexisting_failures`, the PR body starts with a warning that the targeted CI failures are fixed but the suite still fails because of pre-existing failures, so the PR's CI may stay red. It lists the target failures fixed, the pre-existing failures remaining, CI failures not reproduced (environment-dependent), the validation basis, and a validation summary (baseline and patched results, new failures, targets resolved, failures remaining). Potentially flaky tests never reach a PR: they make the result inconclusive. Only test names the sandbox captured are listed. Such a PR is never described as fully validated.

**Models per step.** Root cause and patch can use a stronger model than the other steps: `BUILDFIX_LLM_STRONG_MODEL` for BuildFix's own key, or a key's optional `strong_model`.

On failure: record it and retry patch generation, up to **3 attempts** in total (`BUILDFIX_MAX_PATCH_ATTEMPTS`), then stop and show the failed validation output. Every attempt is used: there is no early stop. Each new attempt gets **every earlier attempt's** problem and log (refusal reason, apply error, or validation problem plus sandbox output), oldest first, in one `<previous_attempts>` block (each entry capped at 8,000 characters, 24,000 in total, oldest dropped first).

**Automatic retries after errors.** A run that ends `failed` because of a *transient* error starts again automatically: up to `BUILDFIX_AUTO_RETRIES` (default **3**) times, waiting `BUILDFIX_AUTO_RETRY_DELAY_SECONDS` × 2ⁿ⁻¹ (30 s, 60 s, 120 s). Transient means a sandbox error, a stuck run the reaper timed out, GitHub 5xx/408/409/425/429 or a network error, an OpenAI connection error or 5xx/429 (not `insufficient_quota`), unparsable model output, or a tool-call budget overrun (`agent_service/retry_policy.py`). Permanent errors stay `failed`: a rejected OpenAI key, GitHub 4xx (missing permission, branch conflict, not found), BuildFix's own refusals, model refusals, and unknown exceptions. `unable_to_fix` is never retried automatically. Each retry goes through the intake gate like a manual one (pause switch, allowlist, one active run per repository, daily cap), starts a new `run_number`, and is recorded as a status change ("Automatic retry n of 3 after an error: …"). `Investigation.auto_retries` counts them; a manual retry resets it.

### 3.7a Bring your own key (OpenAI or OpenRouter)

Optional. Settings has an **OpenAI API key** card. A key is either **organization**-scoped (set by its owners and admins; pays for every investigation in that organization) or **individual** (the user's own; pays for the runs that user starts or retries). The key for a run, in order: the individual key of the user who started or retried it → the organization's key → BuildFix's own key (`OPENAI_API_KEY`). Runs from GitHub webhooks have no starting user. If the chosen key is rejected (401, 403, or 429 out of credit), unreadable, or missing, the run fails with a plain message ("OpenAI rejected the organization's OpenAI key (401). Update or remove it in Settings.") and the key's card shows the error; BuildFix **never** falls back to another key. Each investigation records which kind of key paid for its current run (and whose individual key), never the key.

- **Storage:** `apps.llm_keys.LLMKey`, at most one per organization and one per user. Only AES-256-GCM ciphertext is stored (`crypto.py`), with the owner (`org:<id>` / `user:<id>`) as associated data, so a row can't be moved to another owner; the encryption key is `BYOK_ENCRYPTION_KEY` (32 bytes; `make env` generates it; production refuses to start without it). Rows keep the last four characters, who set it, and the last check's time and error.
- **API** (`/api/llm-keys/`, org-scoped, CSRF for changes, save and check throttled by `llm_key`): `GET` lists my individual key and my organizations' keys; `POST {scope, organization?, api_key}` checks the key with OpenAI (`models.retrieve` on `BUILDFIX_LLM_MODEL`, no tokens) and stores it only if the check passes; `DELETE /<id>/`; `POST /<id>/check/`. Responses never contain a key: `display` is `sk-…` plus the last four characters.
- **Providers (2026-12-22):** a key is for **OpenAI** (default), **OpenRouter**, or **NVIDIA**. An NVIDIA key (`nvapi-…`) stores a model ID (default `NVIDIA_DEFAULT_MODEL` = `nvidia/nemotron-3-ultra-550b-a55b`), is checked with one 1-token Chat Completions request, and its runs use `ChatCompletionsClient` against `https://integrate.api.nvidia.com/v1` (NVIDIA's hosted API has no Responses API): read-only tools in a loop, JSON answers checked against the same schemas (one repair request if an answer doesn't parse), the same error, rejected-key and rate-limit handling. OpenRouter and NVIDIA runs wait out 429s within `LLM_RATE_LIMIT_WAIT_SECONDS` (older name `OPENROUTER_RATE_LIMIT_WAIT_SECONDS` still read). `nvapi-` keys are a redacted token shape. An OpenRouter key (`sk-or-…`) stores a model ID too (`author/model[:variant]`, default `OPENROUTER_DEFAULT_MODEL` = `z-ai/glm-5.3:free`); it is checked with OpenRouter's free `GET /api/v1/key`, and its runs use the same OpenAI SDK pointed at `https://openrouter.ai/api/v1` (OpenRouter's OpenAI-compatible Responses API, without the OpenAI-only `include` of encrypted reasoning) with that model. OpenAI keys and BuildFix's own key always use `BUILDFIX_LLM_MODEL` on OpenAI. With an OpenRouter key the repository's code and CI logs go to whichever provider serves the model; free models are rate-limited and may keep prompts, and the Settings card says so.
- **In the agent:** the worker decrypts the chosen key when the run starts and builds that run's OpenAI client with it; the key is never in the graph state, checkpoints, prompts, logs, exceptions, or sandbox containers.

### 3.8 Dashboard pages
- **Dashboard:** connected repositories, total investigations, full passes (`successful_fixes`; PRs that leave pre-existing failures are counted separately as `fixes_with_preexisting_failures`, and the two add up to completed investigations), failed investigations, recent activity. Investigation lists carry `fix_status` and repositories `latest_fix_status`, so a partial fix shows as a "Partial fix" warning badge everywhere, not as a plain completion.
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

**Validation (Phase 3):** `apply_patch` applies the normalized patch to a copy of the workspace with plain `git apply`. `validate_patch` queues a sandbox job and pauses the graph (LangGraph `interrupt()`); the agent task ends. When the sandbox job stores its `SandboxRun` results, it re-queues the agent, which resumes from the checkpoint. `evaluate_validation` then decides by the test-failure diff (§3.6): `passed` or `passed_with_preexisting_failures` (both accepted), `failed` or `inconclusive` (retry with the reason and test output as feedback), or `unable_to_fix` (baseline passed, dependencies wouldn't install, or attempts exhausted). An accepted validation continues to `create_pull_request` (Phase 4), which moves the investigation to `creating_pr`, then `completed`.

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
| Investigation | repository, workflow_run_id, run_attempt, workflow_name, branch, commit_sha, failure_logs, status, status_reason, error_type, root_cause, affected_files, explanation, confidence, retry_count, run_number (Phase 3: bumped on manual or automatic retry), auto_retries (automatic retries since the last manual start), created_at, started_at, completed_at | unique (repository, workflow_run_id): no duplicate investigations per run; indexes on status, created_at |
| StatusChange | investigation, from_status, to_status, reason, created_at | every transition persisted |
| ProposedFix | investigation, run_number, attempt_number, patch (unified diff, normalized hunk counts), explanation, files_changed, validation_status (pending, passed, passed_with_preexisting_failures, failed, inconclusive, patch_failed, rejected), validation_output, validation_report (targets, targets fixed, pre-existing/new failures, potentially flaky, CI failures not reproduced, baseline/patched summaries; empty for older fixes), exit_code, created_at | unique (investigation, run_number, attempt_number), so a manual retry keeps earlier attempts |
| SandboxRun (Phase 3) | investigation, proposed_fix (null for baseline), attempt_number, kind (baseline/patched), command, install_command, phase reached, exit_code, timed_out, output_tail (redacted), junit summary, report_status, test_results (per-test node ID/outcome/classname/duration; null when unusable or for older runs), rerun_results (isolated re-run of new failures), image, duration_ms, created_at, finished_at | unique (investigation, attempt_number, kind) |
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
| POST | `/api/investigations/{id}/retry/` (owners and admins; only from `failed`/`unable_to_fix`; resets to `pending`, new `run_number`, keeps history, resets `auto_retries`) | 3 |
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

## 8. Deployment (AWS, Phase 6)

Plan and task details: PLAN.md, Phase 6. Two stages: **6A** owner-only production, then **6B** a small invited private beta behind a security gate.

- **Edge:** Route 53 + ACM certificate + Application Load Balancer (HTTPS, HTTP→HTTPS redirect, health checks) with AWS WAF (managed rules, rate limits on the webhook and auth endpoints). `/api/*` and `/admin/` go to `api`, everything else to `web`.
- **App host:** EC2 running Docker Compose (`infra/docker-compose.prod.yml`): `api` (Django + gunicorn), `web` (Next.js production build), `worker` (Celery `agent` queue), `beat` (single instance). Inbound only from the ALB; no SSH (SSM Session Manager).
- **Sandbox host:** a separate EC2 host (`infra/docker-compose.sandbox.yml`) running only `sandbox-runner` (pulling from the job API over HTTPS), the egress proxy, Docker with gVisor (`runsc`), and runner containers. It holds **no** GitHub, OpenAI, Django, database or Redis secrets, only its runner key. Workspaces arrive through version-pinned presigned S3 URLs (1-day expiry; the host has no S3 permissions), and results go back through the job API, which the agent validates against the queued `SandboxRun`. No inbound traffic; IMDSv2 with hop limit 1; `DOCKER-USER` rules block the host, the VPC, private ranges and metadata; install-phase egress goes through a PyPI allowlist proxy (required before the beta).
- **Data:** RDS PostgreSQL 16 (encrypted, PITR, deletion protection, TLS only; separate migrate/app/read-only roles) and ElastiCache, Redis-compatible (TLS + AUTH, encrypted), both in private subnets. Investigation logs and sandbox output stay in PostgreSQL (redacted, size-capped). S3 holds hand-off tarballs, exports and ALB access logs.
- **Secrets:** Secrets Manager (with RDS rotation) and SSM Parameter Store, encrypted with a customer KMS key, rendered per service on each host. CI reaches AWS only through GitHub OIDC.
- **Operations:** ECR (scan on push), CloudWatch Logs/metrics/alarms → SNS, CloudTrail, GuardDuty, AWS Backup, AWS Budgets. Deploys are GitHub Actions → SSM Run Command, with an RDS snapshot before migrations and automatic rollback to the previous image tag.
- **Who can run code:** in 6A only repositories the owner controls (installation-account allowlist, closed registration, private App). In 6B invited users' repositories, only after gate B (dedicated sandbox host with gVisor and egress allowlist, tenant-isolation audit, security review).
- **Infrastructure as code:** CloudFormation in `infra/aws/` (decision D2 in PLAN.md).

**Postponed (Phase 7 or later):** Kubernetes, ECS/Fargate, Auto Scaling, Multi-AZ application hosts, per-job microVMs, Docker socket proxy, X-Ray/OpenTelemetry, microservices.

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
- **Private beta gate.** Registration is invite-only by default (`REGISTRATION_MODE`; single-use, email-bound, hashed invitations from `manage.py create_invite`). BuildFix acts only for GitHub accounts in `GITHUB_ALLOWED_ACCOUNTS` (logins or ids; empty = none), checked at install callback, repository listing/connect, webhook, investigation start, retry and agent start.
- **Spend gate** (`apps/investigations/intake.py`): a global pause (`BUILDFIX_INTAKE_PAUSED` or `manage.py intake pause`), one in-progress investigation per repository (also a partial unique constraint), and `BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY` runs (new investigations + retries, rolling 24 h). Checked with the organization row locked at creation and retry; a paused or disallowed queued investigation fails before any model call.
- **Least-privilege GitHub tokens:** each call uses an installation token narrowed to its one repository and the permissions it needs (read: actions/contents/metadata; PR step: contents + pull_requests write, plus workflows write only when the patch changes `.github/workflows/`; repository listing: metadata only).
- **Auth hardening:** rate limits key on a trusted client IP (`X-Forwarded-For` only from `TRUSTED_PROXY_NETWORKS`, `TRUSTED_PROXY_COUNT` hops; Next.js passes a client-sent header through unchanged, so it's never trusted on its own); per-email login lockout after `LOGIN_FAILURE_LIMIT` failures from any IP. The Django admin is off unless `DJANGO_ADMIN_ENABLED` (off in production). Production settings refuse to load with a weak secret key, `*` hosts, open registration, a `*` allowlist, a non-gVisor sandbox runtime, or proxy hops without proxy networks.
- **Patches** may only add, change or delete regular non-executable files: no symlinks, submodules, executable files or mode changes.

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
| 6 | Deployment + production readiness (AWS) | 6A: ALB/ACM/WAF, RDS, ElastiCache, app host + dedicated sandbox host (gVisor, S3 hand-off, no secrets), Secrets Manager/KMS, CloudWatch/GuardDuty/Budgets, OIDC CI/CD with rollback, backups + restore drills, tenant-isolation audit, automated E2E. 6B: private beta behind a security gate |
| 7 | Hardening and scale | Per-job microVMs, Docker socket proxy, Multi-AZ and more hosts, signed sandbox results, self-service sign-up |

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
