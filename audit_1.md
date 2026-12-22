# BuildFix AI: security and bug audit 1

**Date:** 2026-12-22 · **Scope:** the whole platform at `main` (`8868f4d`), from sign-up to pull request: accounts and sessions, tenant scoping, the GitHub App (install, webhooks, client, tokens, PRs), the agent (workspace, model tools, prompts, patch rules, redaction, validation policy), the sandbox (executor, job API, archives, runner, CI env pass-through), bring-your-own keys, settings, the Compose files and the frontend.
**Method:** code review of every module that handles untrusted input or crosses a trust boundary, plus small probes run against the real functions (shown under each finding). Evidence from the field test (python-slugify, 2026-12-21) is used where it applies. No code was changed for this audit.
**Not covered:** AWS infrastructure (not built yet, Phase 6 S8/S9), a Python dependency CVE scan (`pip-audit` isn't installed and would need a download), load testing.

---

## Summary

> **Remediation, 2026-12-22:** all 13 findings are fixed or mitigated, each test-first with its suite rerun after the change. Still open, by design: H3's fork model (a Phase 6 decision, now on the gate B checklist) and binding every runner key in stage 6B (H4, also on gate B). Full verification is at the end of this report.


The core controls hold up well: the sandbox containment, the runner job API, the GitHub install flow, webhook verification, tenant scoping, CSRF, secrets handling and the frontend all held under review. The serious findings are about **what the model's patch can do once it's accepted**: three ways to fake or bypass validation, and one way for a patch to run with the repository's CI secrets before anyone reviews it. Those matter most once repositories or logs can carry hostile content (prompt injection), which is exactly where the field test is heading.

| # | Finding | Severity | Status |
|---|---|---|---|
| H1 | CI env pass-through lets `PYTEST_ADDOPTS` / `PYTEST_PLUGINS` through | **High** | ✅ fixed |
| H2 | An obfuscated pytest hook in `conftest.py` passes the patch rules | **High** | ✅ fixed |
| H3 | BuildFix branches run the repo's CI, with its secrets, before review; with the Workflows permission a patch can change that CI | **High** | ✅ mitigated (fork model open) |
| H4 | One runner key can claim every organization's runs | **High** for stage 6B, Medium now | ✅ fixed (keys bindable; gate B requires it) |
| M1 | Repository files go to OpenAI unredacted; `.env` and key files can be read | **Medium** | ✅ fixed |
| M2 | A patch may "fix" a failure by changing the target test's expected value | **Medium** | ✅ fixed (flagged) |
| M3 | Prompt injection through repository files and logs is unmitigated beyond human review | **Medium** | ✅ mitigated |
| L1 | Any organization member can retry investigations (paid runs) | Low | ✅ fixed |
| L2 | Registration says when an email already has an account | Low | ✅ fixed (invite/closed modes) |
| L3 | Per-email login lockout lets anyone lock a known user out | Low | ✅ fixed |
| L4 | A non-redirected GitHub download is read fully into memory before the size cap | Low | ✅ fixed |
| L5 | A database conflict inside webhook handling is reported as "duplicate delivery" | Low (bug) | ✅ fixed |
| L6 | The diagnosis can claim failures that only an environment change fixes, wasting paid attempts | Low (quality) | ↩ fix reverted (owner's decision, 2026-12-22) |

---

## High

### H1. CI env pass-through lets pytest-control variables through

**Where:** `backend/apps/sandbox_service/env_policy.py:39` (`_DENIED_PREFIXES`).
**What:** the CI env pass-through (added 2026-12-22) passes the failing workflow's plain `env:` values to the sandbox's test step. The denylist covers `PYTHON*`, `PIP_*`, `LD_*`, proxies and others, but not `PYTEST_*` or other variables that change how the test run behaves. A patch that edits the workflow's `env:` therefore controls the sandbox's pytest command line, bypassing the patch rules that forbid test-selection settings and plugins (invariant 5).
**Probe:**
```
check_env({'PYTEST_ADDOPTS': '-p no:junitxml --deselect tests/x.py'})   -> ACCEPTED
check_env({'PYTEST_PLUGINS': 'evil'})                                    -> ACCEPTED
check_env({'COVERAGE_PROCESS_START': 'x'})                               -> ACCEPTED
check_env({'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})                       -> ACCEPTED
```
**Impact:** `PYTEST_PLUGINS` / `PYTEST_ADDOPTS=-p <module>` load a module as a plugin, and a plugin can rewrite every test outcome, which turns into a fake `passed`. `--deselect` / `-k` / `-x` are mostly caught by the "tests may not disappear" rule, but the plugin route isn't.
**Fix:** deny the `PYTEST_` and `COV_` prefixes and `COVERAGE_*`. Better, switch from a denylist to a **positive rule**: refuse any name that a known tool reads (`PYTEST_*`, `PY*`, `PIP_*`, `UV_*`, `SETUPTOOLS_*`, `DISTUTILS_*`, `COV*`, `TOX_*`, `NOX_*`, `HYPOTHESIS_*`, `DJANGO_SETTINGS_MODULE`...). Also have the executor set `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` and `PYTEST_ADDOPTS=` in its own `ENVIRONMENT`, which always wins. Add escape tests for each.

**Status: ✅ fixed.** `env_policy.py` now also denies the `PYTEST_`, `COV` (covers `COVERAGE_*` and `COV_*`), `SETUPTOOLS_`, `DISTUTILS_`, `TOX_`, `NOX_` and `HYPOTHESIS_` prefixes, in any case. The executor's own `ENVIRONMENT`, which always wins, now sets `PYTEST_ADDOPTS=""` and `PYTEST_PLUGINS=""`, so even an unexpected path can't add pytest flags or plugins. Plugin autoloading was left on, because real projects depend on installed plugins such as pytest-django. Tests: 10 new unsafe-variable cases and 3 strict-check cases (`test_ci_env.py`), the minimal-environment test now requires both pins, and the real-container test asserts them.

### H2. An obfuscated pytest hook in `conftest.py` passes the patch rules

**Where:** `backend/apps/agent_service/patching.py:26` (`_PYTEST_HOOK`) and `:280`.
**What:** the rule against pytest hooks looks for added lines that start with `def pytest_…` or `@hookimpl`. `conftest.py` files are loaded by pytest automatically, and a patch may add or change them as long as no deselect pattern appears. A hook defined any other way gets through.
**Probe:** this patch is **accepted** by `check_patch_rules`:
```python
# new file tests/conftest.py
import pytest
def _fix(item, call):
    out = yield
    out.get_result().outcome = "passed"
globals()["pytest_" + "runtest_makereport"] = pytest.hookimpl(hookwrapper=True)(_fix)
```
**Impact:** every test reports `passed`, validation accepts the fix, and a PR opens claiming the fix was proven. The model would only write this if it were steered there (prompt injection, M3), but nothing in code stops it.
**Fix:** refuse any patch that adds or changes a `conftest.py`, or any Python file a `pytest_plugins` entry points to, unless the change is limited to lines the rules can understand. The simplest robust rule is: **no conftest changes at all** (the PR can suggest them in text). Add a second, independent check in the sandbox: run the check with `-p no:cacheprovider -o python_files=…` is not enough, so compare the JUnit report's outcomes with a second run where the patched `conftest.py` files are replaced by the baseline's. If they differ, mark the result `inconclusive`.

**Status: ✅ fixed** (the patch-rule part; the second sandbox run was not built). `patching.py` now:
- refuses any patch that adds or changes a `conftest.py`, anywhere in the repository;
- treats `hookimpl` anywhere on an added line, and any quoted string starting with `pytest_` (a hook name built or registered at run time), as a pytest hook in every Python file;
- refuses `pytest11` entry points added to `pyproject.toml`, `setup.cfg` or `setup.py`, which would load a module as a plugin after install.

Tests: 10 new cases in `test_patching.py` (the obfuscated hook from the probe, three conftest edits, three indirect hook registrations, three entry-point forms). The existing case "fixtures in conftest.py are ordinary code" is now a refusal. Agent suites: 360 passed.

### H3. BuildFix branches run the repository's CI with its secrets before review

**Where:** `backend/apps/agent_service/pull_requests.py` (`open_pull_request`, which creates `buildfix/…` refs in the repository itself) and `backend/apps/github_integration/client.py:42` (`WRITE_WORKFLOWS`).
**What:** BuildFix pushes its branch to the repository, not to a fork. Pushes made with a GitHub App token **do** trigger workflows (only `GITHUB_TOKEN` pushes don't), so the repository's `on: push` workflows run on the `buildfix/…` branch with the repository's secrets **before a human reviews the PR**. The field test confirmed it: CI ran on `buildfix/5-347d0ef-r3` the moment the branch was created. Since 2026-12-22 the App can also be given the Workflows permission, and a patch that touches `.github/workflows/` is then committed, so the patch can change the very workflow that runs.
**Impact:** any code in an accepted patch runs in CI with the repository's secrets, unreviewed. With H2 or M3 that's an exfiltration path. With workflow edits it's a direct one: add a step that prints or sends a secret.
**Fix (in order of strength):**
1. Don't commit workflow changes. Keep the Workflows permission off, and when a fix needs a CI change, open the PR with the code part only and put the suggested workflow edit in the PR text. Revert the `WRITE_WORKFLOWS` path, or gate it behind a per-repository opt-in that's off by default.
2. Tell users (setup docs, Settings page) to exclude `buildfix/**` from `on: push` triggers and to rely on `pull_request` workflows, which GitHub can hold for approval.
3. Longer term: push the branch to a BuildFix-owned fork and open a cross-repository PR. Fork PRs don't get the base repository's secrets.

**Status: ✅ mitigated (fixes 1 and 2 done; 3 remains a Phase 6 decision).**
- New setting `BUILDFIX_ALLOW_WORKFLOW_CHANGES`, **off by default** (`config/settings/base.py`, `.env.example`). With it off, `check_patch_rules` refuses any change under `.github/workflows/`. The agent gets that reason as feedback and retries with a code-only fix, and the PR step (`tree_entries`) refuses such a patch a second time. Other `.github/` files still follow the existing `allow_ci` rule.
- SPEC §2 now says workflow changes are off by default and tells repositories to exclude `buildfix/**` from `on: push` triggers.
- Still open: pushing BuildFix branches to a fork (fix 3), so even code-only patches don't run with the repository's secrets before review. Until then, the trigger exclusion is the repository owner's job.

Tests: the workflow refusal and opt-in (`test_patching.py`), an end-to-end run where a workflow-editing patch is rejected and the agent's next code-only patch validates (`test_validation_workflow.py`, inline and through the job API), and the PR-step refusal with the opt-in (`test_pull_request.py`). The CI env pass-through test now opts in explicitly.

### H4. One runner key can claim every organization's runs

**Where:** `backend/apps/sandbox_service/leases.py:182` (`claim_next`), `runner_auth.py`.
**What:** a runner key isn't bound to an organization. `claim_next` hands any queued run to any valid key, together with a signed URL for that run's workspace archive (the repository's source at the failing commit), and accepts results for it.
**Impact:** today (stage 6A, the owner's repositories only) this is acceptable. In stage 6B, a container escape on the sandbox host (the risk the dedicated host exists to contain) gives the attacker the runner key, and with it: every tenant's source code as runs are queued, and the ability to post forged results that turn into PRs.
**Fix before gate B:** bind keys to organizations (or to a pool per tenant) and filter `claim_next` by them; run one sandbox host or VM per tenant, or rotate runner keys per job via short-lived credentials. Add to PLAN.md gate B.

**Status: ✅ fixed in code; enforced at gate B.** `SandboxRunnerKey` has an optional `organization` (migration `sandbox_service.0005`). `claim_next` filters by it, so a bound key never sees another organization's runs, archives or leases. An unbound key stays a shared pool, which is right for stage 6A (the owner's repositories only). `manage.py runner_key create <name> --organization <id>` binds a key, and `runner_key list` shows each key's scope. PLAN.md's gate B checklist now requires every key bound and a sandbox host per tenant or pool, plus the H3 fork or trigger-exclusion step. Tests: a bound key skips an older run from another organization and gets 204 afterwards; an unbound key claims anything; the command binds and lists. Sandbox, runner and cut-over suites: 652 passed.

---

## Medium

### M1. Repository files go to OpenAI unredacted; secret files can be read

**Where:** `backend/apps/agent_service/tools.py:122` (`read_file`), `:137` (`search_code`).
**What:** logs and test output pass through `redact()` before reaching the model (invariant 6), but file contents returned by the model's tools don't. The tools also don't refuse secret-looking files: `.env`, `*.pem`, `id_rsa`, `.npmrc`, `.pypirc` can all be read. The patch rules already refuse to *write* those names (`patching.py` `_SECRET_NAMES`); reading isn't covered. Tool results also end up in agent state and checkpoints in the database.
**Impact:** a credential committed to a repository is sent to OpenAI and stored in BuildFix's database.
**Fix:** run `redact()` on every tool result, and have `read_file` / `search_code` / `list_files` skip names matching `_SECRET_NAMES`. Tests for both.

**Status: ✅ fixed.** The secret-file pattern moved to `redact.py` (`SECRET_FILE_NAMES`, `is_secret_file`) and the patch rules use the same one. `RepoTools` hides those files from `list_files` and `search_code`, answers "no such file" for `read_file`, and passes every tool result through `redact()`. `read_excerpt`, which loads files into the agent state and checkpoints, skips them too and redacts the rest. Trade-off: if a file contains a credential, the model sees `[REDACTED]` in its place, so a patch whose context lines include that spot won't apply; the patch rules already refuse patches containing credentials. Tests: `test_workspace_and_tools.py` (secret files hidden from all three tools and the excerpt reader; tokens redacted in read, search and excerpt). Agent suites: 366 passed.

### M2. A patch may "fix" a failure by changing the test's expected value

**Where:** `backend/apps/agent_service/patching.py:273` ("changing an assertion is fine; dropping one weakens the test").
**Probe:** changing `assert cart_total([1, 2]) == 3` to `== 4` (matching the bug) is **accepted** by the patch rules, and the target then passes in the sandbox.
**Impact:** a validated PR that makes CI green by agreeing with the bug. Human review should catch it, but the PR currently presents it as a proven fix.
**Fix:** when a patch changes lines in a target test's own file, label the validation in the PR and dashboard as "the fix changes the failing test itself", and don't use the word "validated" for it. Consider refusing assertion changes in target tests unless the root cause names the test as wrong.

**Status: ✅ fixed (flagged, not refused).** The validation report now records `target_tests_changed`: the files of claimed target tests that the patch edits. When it's non-empty, the PR body opens with a warning, "This fix changes the failing test itself", before the root cause, and the dashboard shows the same warning above the fixed tests. It's still accepted, because sometimes the test really is wrong, but a reviewer can no longer miss it. Tests: three policy tests (single test, untouched, module target), one PR-body test (warning present and first), one frontend test.

### M3. Prompt injection through repository files and logs

**Where:** the agent prompts (`apps/agent_service/prompts/`), tools, logs.
**What:** untrusted text (CI logs, any repository file, e.g. the `AGENTS.md` in python-slugify) is correctly placed in delimited user-message blocks, and the model has only read-only tools (invariant 3). But nothing limits what the *patch* may contain beyond the patch rules. A crafted file or log can steer the model into writing H2-style code, a workflow change (H3) or a quiet backdoor that still passes the tests.
**Impact:** bounded by H1–H3 and by human review of the PR.
**Fix:** close H1–H3 first, since they're what make injection dangerous. Then: in the PR, list every file the patch touches outside the files named in the root cause; refuse patches that add network calls, `subprocess`, `eval`/`exec` or new dependencies without saying so in the PR summary.

**Status: ✅ mitigated.** H1, H2 and H3 (the routes that made injection dangerous) are fixed or mitigated, and M1 keeps secrets out of what the model reads. The PR body now adds two sections when they apply (`pull_requests.scope_sections`):
- "Changes outside the diagnosed cause": files the patch touches that the root cause didn't name.
- "Worth a close look": added code that runs a process, makes network calls, runs code built at run time, deserializes data or reads environment variables, plus any change to dependency files.

These are reported, not refused, since legitimate fixes sometimes need them; the reviewer decides. Prompt injection can't be fully prevented in an LLM product; the remaining control is human review of every PR, which BuildFix never merges. Tests: a patch touching an extra file, adding `subprocess` and a dependency gets both sections with the right entries; a focused patch gets neither.

---

## Low

**L1. Any member can retry investigations.** `apps/investigations/views.py:84`. Connecting and disconnecting repositories require owner/admin, but retry (a paid run, possibly on the organization's own OpenAI key) is open to developers. The daily cap and the throttle (20/hour) limit it. *Fix:* require owner/admin, or count retries against a per-user cap.

**✅ Fixed:** retry now needs owner or admin (`is_org_admin`) and answers 403 otherwise. Test: a developer gets 403, nothing is queued, the status is unchanged. The BYOK test that retried as a developer now uses an admin.

**L2. Registration reveals existing accounts.** `apps/accounts/serializers.py:43` answers "An account with this email already exists." Login is careful not to reveal this. Invite-only mode limits it. *Fix:* return the same success-looking response and email the existing user instead (once email exists), or at least answer generically.

**✅ Fixed for invite and closed modes** (the only ones production allows): an existing email is no longer checked in the serializer; the service answers exactly like an unusable invitation, also when someone holds a valid invite for an email that already has an account. Open mode (development only) keeps the helpful message. Tests: identical status and body for taken and free emails, with and without an invite; a valid invite for an existing account creates nothing and stays unused.

**L3. Login lockout can be triggered by anyone.** `apps/accounts/lockout.py`: 10 failures for an email lock it for 15 minutes from any IP. That's a deliberate trade-off against password spraying. *Fix (later):* lock per (email, IP) and add a slower global per-email limit.

**✅ Fixed:** `LOGIN_FAILURE_LIMIT` (10) now counts per email **and** client IP, and the new `LOGIN_FAILURE_GLOBAL_LIMIT` (50) counts per email across all IPs. One attacker locks only their own IP; a distributed attack still hits the global limit. Keys stay hashed. Tests: the attacker's IP is locked while the owner logs in from another; the cross-IP test now uses the global limit.

**L4. Downloads not redirected are read fully before the cap.** `apps/github_integration/client.py:499`. `_request` uses a non-streaming `get`. If GitHub answers a log or tarball request directly instead of redirecting, the whole body is in memory before `_cap` runs. *Fix:* stream the first request too.

**✅ Fixed:** `_download` streams the first response as well and caps it while reading (`_read_capped`); error bodies are read up to 64 KiB. The unused `_cap` helper was removed. Test: a direct 1 MiB response with a 10 KiB cap stops after a few chunks.

**L5. Webhook conflicts look like duplicates.** `apps/github_integration/views.py:191`. Any `IntegrityError` raised *inside* `webhooks.handle` (not only the delivery-ID one) is answered "duplicate delivery" with 200, and the delivery record is rolled back, so the event is lost silently. *Fix:* catch the delivery-ID conflict only around the `create`, and let other errors return 500 so GitHub redelivers.

**✅ Fixed:** only the delivery-ID insert is wrapped in its own savepoint; any other error rolls back the whole delivery and returns 500. Test: a conflict raised inside handling gives 500 and records nothing; the redelivery is then processed normally.

**L6. Environment-only failures waste attempts.** Investigation 2 (buildfix-demo) claimed a test that only an environment variable could fix and spent 7 paid runs. The CI env pass-through helps, but the diagnosis still has no notion of "not fixable in code". *Fix:* when a claimed target fails the same way in the baseline and in every attempt, stop early as `unable_to_fix` with "environment-dependent" instead of using all three attempts.

**✅ Fixed:** from attempt 2, if the same tests fail with the same outcome, failure kind and exception type in the baseline, the previous attempt and this one, the run stops as `unable_to_fix` with an "environment-dependent" reason instead of spending attempt 3. It never fires when the exception type is unknown. Tests: identical failures stop after 2 attempts; a failure that changes keeps retrying and succeeds; failures without an exception type never stop early.

**Update 2026-12-22: reverted.** In the field test (S7 on GLM 5.3) the early stop fired on a repeated *code* mistake (two different wrong assertions, same exception type) and called it environment-dependent, ending a run that a third attempt might have fixed. At the owner's request the early stop is removed: every run uses all 3 attempts, and each attempt now sees every earlier attempt's errors.

---

## What held up

| Area | Checked | Result |
|---|---|---|
| Sessions and CSRF | login/register CSRF-protected even when anonymous; `SameSite=Lax`; secure cookies, HSTS and SSL redirect in prod; session rotated on login | ✓ |
| Passwords and login | Django validators, Argon2, same message for unknown email or wrong password, per-email lockout, throttling on the real client IP (`client_ip.py` trusts `X-Forwarded-For` only from configured proxies) | ✓ |
| Registration | invite tokens hashed, single-use, bound to an email, row-locked; unknown mode fails closed; prod refuses open registration | ✓ |
| Tenant isolation | all API views go through `OrgScopedMixin`; connect/disconnect/install need owner/admin; BYOK org keys need owner/admin, non-members get 404 | ✓ |
| GitHub install | signed, single-use, session-bound state; installation proven through the user's OAuth token; allowlist enforced; an installation can't move between orgs | ✓ |
| Webhooks | HMAC-SHA256 over the raw body in constant time; size cap before reading; delivery IDs deduplicated; fork runs, bot branches and bot actors ignored; installation must match | ✓ |
| GitHub client | host allowlist; one hand-followed redirect, token never sent to storage hosts; tokens scoped to one repository and the needed permissions; branch names restricted to `buildfix/…`; errors never contain tokens | ✓ |
| Workspace | tar extraction refuses absolute paths and `..`, skips links and devices, caps files and bytes, `chmod 644`; model tools resolve paths inside the workspace and skip symlinks | ✓ |
| Sandbox | fresh container, uid 10001, read-only root, no capabilities, no-new-privileges, CPU/memory/PID limits, size-capped tmpfs, network removed and proven gone before tests, PyPI-only egress proxy, gVisor in the current dev stack; 21/21 escape tests under runc and runsc | ✓ |
| Job API | runner keys hashed, constant-time, revocable; leases single-use and hashed; archive URLs signed, short-lived, bound to the lease, digest and size; results strictly validated and re-redacted | ✓ |
| BYOK | AES-256-GCM with the owner as associated data; key never returned; no fallback to another key on failure; checked against OpenAI before saving; throttled | ✓ |
| Secrets at rest | `.env` and `.runner.env` mode 600 and git-ignored; no secrets tracked in git; prod refuses a missing or weak `BYOK_ENCRYPTION_KEY`, `*` allowlist and open registration | ✓ |
| Compose (dev) | API, frontend, Postgres and Redis published on localhost only or not at all; only the runner mounts the Docker socket; proxy read-only, unprivileged | ✓ |
| Frontend | no `dangerouslySetInnerHTML`; external links only to GitHub (`safeGithubUrl`); post-login redirect only to same-site paths (`safeNext`); strict CSP with `frame-ancestors 'none'`; no tokens in browser storage | ✓ |
| Dependencies | `npm audit --omit=dev`: 0 vulnerabilities. Backend: Django 5.2.20, DRF 3.18.3, PyJWT 2.15.1, cryptography 51.0.1, httpx 0.29.0 (no Python CVE scan run) | ✓ / partial |

---

## Recommended order

1. **H1** (small, isolated: extend the env denylist and pin `PYTEST_*` in the executor), then **H2** (no conftest changes in patches).
2. **H3:** turn the Workflows commit path off by default and document the `buildfix/**` trigger exclusion. Decide on the fork model for Phase 6.
3. **M1, M2** before batch C of the field test (it exercises test-weakening, S15).
4. **H4** goes on the gate B checklist in PLAN.md.
5. Lows as convenient. **L5** is a one-line fix.

Each fix should land test-first with an escape or regression test, as the project's rules require. Run a Python dependency scan (`pip-audit` or `uv`'s audit once available) before the AWS deployment.

---

## Remediation verification (2026-12-22)

| Check | Result |
|---|---|
| Backend, PostgreSQL 16 | **1491 passed**, 25 skipped |
| Backend, SQLite | **1487 passed**, 29 skipped |
| Docker containment, runc (`make test-docker`) | **21/21** |
| Docker containment, gVisor (`make test-docker-runsc`) | **21/21** |
| Frontend (Vitest) | **63 passed**; ESLint and `tsc` clean |
| ruff, ruff format, mypy --strict | clean (219 files) |
| Migrations | one new (`sandbox_service.0005_runner_key_organization`), `makemigrations --check` clean |
| OpenAPI | unchanged |
| ShellCheck, `git diff --check` | clean |
| Dev stack | rebuilt under gVisor, migrated, runner healthy |

New settings: `BUILDFIX_ALLOW_WORKFLOW_CHANGES` (default `false`), `LOGIN_FAILURE_GLOBAL_LIMIT` (default 50). Changed: `LOGIN_FAILURE_LIMIT` now counts per email and IP. New command option: `runner_key create --organization <id>`. No new dependencies.

**Behaviour changes to know about:**
- Patches can no longer change `conftest.py` or `.github/workflows/` (the latter unless the new setting is on).
- Only owners and admins can retry.
- Repository credential files are invisible to the model.
- Runs that fail identically twice stop early as "environment-dependent".
