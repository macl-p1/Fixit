# BuildFix AI: security and bug audit 2

**Date:** 2026-12-22 · **Scope:** the whole platform at `main` (`d7abbe0`). Two parts:
1. A re-check that every audit 1 fix still holds.
2. A full review of everything added since audit 1 (`e1ed867`, 60 files, about 3,200 lines):
   - provider keys for OpenRouter and NVIDIA, the Chat Completions client and rate-limit waits;
   - automatic retries, polling for missed runs, the reproduce-first step;
   - snippet edits, per-step models, refusing test-only fixes;
   - feedback history, the validation-policy changes (unchanged targets, the safer skip rule), the redaction changes;
   - the frontend key card.

**Method:**
- Code review of every changed module and of the paths it touches.
- Probes run against the real functions. One probe used a temporary test file, deleted afterwards. A real `pytest` run on a toy project in the scratchpad. Each probe is shown under its finding.
- Scanners: pip-audit, bandit, npm audit, a secret scan of the full git history, and Django `check --deploy` on the production settings.
- Live requests to the local stack.
- The full regression suites (see Verification).

No product code was changed for this audit.

**Not covered:**
- AWS infrastructure (not built yet; S8/S9).
- Load testing.
- A semgrep run: it needs a large download and its rules overlap with bandit and the review.
- The GitHub App's permission settings on github.com (not readable from here).

---

## Summary

> **Remediation, 2026-12-22:** H1, H2, M1 (option a), M2, L1–L4 and I1–I2 are fixed, each test-first, with the full suites rerun (see Verification). Left: **L5**, removing the GitHub App's Workflows permission, which only the owner can do on github.com; and **I3**, left as is by choice.

Audit 1's fixes all still hold, and the scanners found nothing exploitable. The new findings are in the new code:

- **H1:** a patch can still fake a green test run without any pytest hook, by monkeypatching pytest itself from ordinary source code. This is the same class of problem as audit 1's H2, reached by a different route.
- **H2:** missed-run polling, added to recover dropped webhooks, checks for fork runs less strictly than the webhook path. A run from a deleted fork would be investigated, and its code pushed to a `buildfix/` branch in the base repository, where CI runs with the repository's secrets.

The mediums are the new skip rule (it accepts a skip that the patch itself caused) and gaps in the code-aware redaction. The gaps matter more now that repository code can go to third-party providers.

| # | Finding | Severity | Verdict |
|---|---|---|---|
| H1 | A patch can make failing tests pass by monkeypatching pytest/unittest internals from any imported module | **High** | ✅ fixed |
| H2 | Missed-run polling treats a run with no head repository (a deleted fork) as a same-repository run | **High** | ✅ fixed |
| M1 | The safer skip rule counts a target as fixed when the patch made it skip by changing source code a skip condition reads | **Medium** | ✅ fixed (option a) |
| M2 | Code-aware redaction misses unquoted secrets in config files and several secret-file names and token shapes | **Medium** | ✅ fixed |
| L1 | Rate-limit waits and timed-out retries let one organization's throttled key hold the shared agent workers | Low (6A), Medium (6B) | ✅ fixed |
| L2 | Parallel tool calls in one model turn aren't counted against the per-step tool budget | Low | ✅ fixed |
| L3 | A snippet edit on a non-UTF-8 file, or a provider reply with no choices, crashes the run instead of giving feedback | Low (bug) | ✅ fixed |
| L4 | A retry can start while the timed-out worker is still alive; the status compare-and-swap doesn't include the run number | Low | ✅ fixed (not reachable with the defaults) |
| L5 | The GitHub App still holds the Workflows permission, which the code no longer uses by default | Low (least privilege) | ⏳ owner action on github.com |
| I1 | The JUnit DTD check is bypassed with UTF-16; harmless with expat 2.11 | Info | ✅ fixed |
| I2 | Free OpenRouter models may log or train on prompts, which include repository code | Info (governance) | ✅ warning added |
| I3 | `/api/schema/` is public in production; HSTS preload is off | Info | Left as is (see I3) |

---

## Audit 1 fixes: re-check

| Audit 1 | Still holds? | How checked |
|---|---|---|
| H1 pytest-control env denied, executor pins `PYTEST_ADDOPTS`/`PYTEST_PLUGINS` | ✅ | `env_policy.py` unchanged; `test_ci_env.py`; the real-container test under runsc |
| H2 conftest changes and hooks refused | ✅ as written, but see **H1** (a route around it) | `patching.py`; probes |
| H3 workflow changes refused unless `BUILDFIX_ALLOW_WORKFLOW_CHANGES` | ✅ default `False`, not set in the local `.env` | settings; tests |
| H4 runner keys bindable to an organization | ✅ | `leases.py`; tests |
| M1 secret files hidden, `redact_code` | ✅ partly; gaps in **M2** | probes |
| M2 `target_tests_changed` flag | ✅ | tests; seen in field test S15 |
| M3 scope sections in the PR | ✅ | tests |
| L1–L5 | ✅ | tests |
| L6 | ↩ reverted by the owner (2026-12-22), still reverted | `nodes/validate.py` |

---

## High

### H1. A patch can make failing tests pass by monkeypatching pytest itself

**Where:** `backend/apps/agent_service/patching.py:27` (`_PYTEST_HOOK`) and `check_patch_rules`.

**What:** the patch rules look for pytest hook definitions (`def pytest_…`, `hookimpl`, quoted `pytest_` names), `pytest_plugins`, skip markers and conftest changes. Any module the tests import runs at import time, though, and can replace pytest's own machinery. One line in a package's `__init__.py` is enough:
```python
import pytest
pytest.Function.runtest = lambda self: None   # every test "passes" without running
```
Other routes work the same way: `_pytest.runner.call_and_report`, `_pytest.reports.TestReport`, `unittest.TestCase.run`.

**Probe 1, patch rules:** every one of these is **accepted** by `check_patch_rules`.
```
runtest no-op            ok=True      (pkg/__init__.py: pytest.Function.runtest = lambda self: None)
_pytest runner           ok=True      (import _pytest.runner as r; r.call_and_report = ...)
report outcome           ok=True      (TestReport.outcome = 'passed')
unittest TestCase.run    ok=True      (unittest.TestCase.run = lambda self, r=None: r)
```

**Probe 2, real pytest** (toy project, the same JUnit options the sandbox uses):
```
before: 1 failed   <testcase name="test_add" ...><failure ...
after:  1 passed   <testcase name="test_add" ... />          (only pkg/__init__.py changed)
```
The test-failure diff would see the target go from failed to passed, with no test lost: **`passed`**, and a PR.

**Impact:**
- This is the same outcome as audit 1's H2: a faked validation that opens a PR.
- It needs the model to write such a line. That happens through prompt injection in repository files or logs (M3 in audit 1), or a model shortcut like field test S15.
- Human review is the last line of defence. The line sits in a non-test file, so neither the M2 "target test changed" warning nor the conftest rule fires. Only M3's "outside the diagnosed cause" note might.

**Fix (recommended):**
1. **Canary tests (the robust control).** In every validation run, the executor adds two tests of its own, outside the repository tree and collected alongside the targets: one that must fail and one that must pass. If the failing canary passes, or the passing one fails, or either is missing, the run's verdict is `inconclusive` whatever else it says. Monkeypatching pytest, unittest or the reports then shows up as a broken canary, however it was written. Escape tests: each of the four probes above must end `inconclusive`.
2. **A cheap first filter.** Refuse added lines in `.py` files that mention `_pytest`, `pytest.(Function|Item|Class|Module|Package|Session|Config)`, `.runtest`, `TestReport`, `CallInfo`, `unittest.TestCase.run` / `unittest.TestResult`, or that assign into `sys.modules`. This alone isn't enough (`getattr` games get around it), which is why item 1 is the real fix.

**Status: ✅ fixed (both parts).**
- **Control test.** `sandbox-images/python3.12/buildfix_canary.py` is installed in the sandbox image and loaded in every pytest run with `-p buildfix_canary`. It adds one `xfail(strict=True)` test, inserted first (so `-x` can't stop the run before it) and after pytest's own `-k`/`-m` selection (so it is never deselected).
  - The JUnit parser takes it out of the per-test results and the counts (`Report.canary`). The runner posts it as `canary`, checked against a fixed set of values, and it is stored on `SandboxRun.canary` (migration `sandbox_service.0006`). A runner from before this change posts no `canary`, which is stored as `""`.
  - The policy calls the patched pytest run **inconclusive** unless the canary is `skipped` (xfailed). The reason names BuildFix's control test.
- **Line filter.** Added lines in `.py` files that mention `_pytest`, `pytest.Function/Item/Class/Module/Package/Session/Config/CallInfo`, `runtest`, `TestReport`, `CallInfo`, `unittest.TestCase.run/TestResult/TextTestResult`, `sys.modules[`, `atexit`, `junit` or `buildfix_canary` are refused. So is any file named `buildfix_canary*`, which would shadow the control test.
- **Tests:**
  - 10 refused lines and 4 ordinary lines that must still pass (`test_patching.py`);
  - the JUnit split, including a tampered canary and a report with no canary (`test_junit.py`);
  - the posted `canary` saved, missing, and refused when odd (`test_runner_results.py`);
  - missing, passed, failed and error canaries → inconclusive, an honest one changes nothing (`test_validation_policy.py`);
  - **in the real image under runsc**, `test_the_control_test_catches_a_monkeypatched_pytest`: an honest repo with `-x` gives `skipped`, and the `pytest.Function.runtest` monkeypatch gives a faked `passed` test and a `failed` canary.
- **What it can't catch:** code that runs in the same process can still special-case the control test by name, or rewrite the JUnit file at exit. The line filter refuses the obvious forms of both (`buildfix_canary`, `junit`, `atexit`). A determined, targeted patch remains possible, and human review of the PR stays the backstop.

### H2. Missed-run polling investigates runs from deleted forks

**Where:** `backend/apps/github_integration/client.py:295` (`is_from_fork`), used by `services._check_run`, reached from `poll_missed_failures` (`services.py:244`).

**What:** the webhook path refuses a run unless `head_repository.id` equals the repository's id, so a missing head repository counts as a fork. The client used by polling (and by `start_for_repository`) computes:
```python
is_from_fork = head_repo_id is not None and head_repo_id != repo_id
```
So a run whose `head_repository` is `null` counts as **not** a fork. GitHub returns `null` there when the fork has since been deleted.

Polling (on by default, every 5 minutes, looking back 60 minutes) then finds that run among "failed runs with no investigation". The webhook path refused it, so it has none, and polling starts it.

**Probe:**
```
head_repository = None, event = pull_request, actor = stranger
is_from_fork = False
_check_run: ACCEPTED
```

**Impact.** An outside contributor opens a pull request from a fork with code that fails CI, then deletes the fork. Within the hour, polling makes BuildFix:
1. run that contributor's code in the sandbox. Stage 6A promises only owner-controlled code runs (invariant 9).
2. create `buildfix/<id>-<sha>` **in the base repository**, starting from the fork's head commit (`pull_requests.py:370` uses `investigation.commit_sha`).

A push to a same-repository branch runs the repository's workflows **with its secrets**. That is the outcome audit 1 H3 was about, now reachable by an outsider without any prompt injection.

The polling path is also slightly weaker on bot runs: the client looks at `triggering_actor or actor`, while the webhook path refuses the run if either one is the BuildFix bot.

**Fix:**
- Fail closed: `is_from_fork = head_repo_id != repo_id`, so a missing head repository counts as a fork.
- Check both `actor` and `triggering_actor` for the bot, as the webhook does.
- Optionally, investigate only `push` events and `pull_request` events whose head repository is the base repository.
- Tests: a polled run with `head_repository: null` is refused; a run started by the bot and re-run by a human is refused.

**Status: ✅ fixed.**
- `client.get_workflow_run` now fails closed: `is_from_fork = head_repo_id is None or head_repo_id != repo_id`. An existing test had asserted the opposite; it now asserts the fork verdict.
- `WorkflowRun` carries every actor GitHub reports (`actor_logins`), and `_check_run` refuses the run if any one of them is the BuildFix bot.
- I didn't add an event filter. With the fork check closed, it adds nothing, and it would drop real `workflow_dispatch` and `schedule` failures.
- Tests: `test_json_shapes_are_parsed_defensively` (null head repository → fork), `test_both_actors_are_reported`, `test_a_bot_run_rerun_by_a_person_is_not_started` (polling).

---

## Medium

### M1. The safer skip rule accepts a skip that the patch caused through source code

**Where:** `backend/apps/agent_service/validation_policy.py` (the skipped-target branch and `_could_cause_skips`, line 203).

**What:** a target that failed in the baseline and is skipped with the patch counts as **fixed** unless the patch:
- touches the test's own file, a conftest above it, fixtures above it, or pytest settings; or
- deletes or renames a file.

A skip condition, though, often reads source code: `@pytest.mark.skipif(not cart.HAS_DISCOUNTS, …)`, `if not backend.available(): pytest.skip()`. A patch that turns such a flag off "fixes" the test by disabling it.

The baseline and the patched run use the same sandbox environment, so a target that goes from failed to skipped was **always** made to skip by the patch. The rule decides whether that is legitimate, and today any source change passes.

**Probe** (temporary test, deleted after the run):
```
baseline: tests/test_cart.py::test_total failed
patched:  tests/test_cart.py::test_total skipped
patch:    src/shop/cart.py  -HAS_DISCOUNTS = True  +HAS_DISCOUNTS = False
verdict:  passed, accepted, targets_fixed = [test_total], skipped_in_targets = [test_total]
```
The PR does say "Skipped by the project itself" and asks the reviewer to check the skip reason, so a careful reviewer catches it.

**Fix (options, owner's call since the rule is an owner decision):**
- (a) **Smallest change:** a run whose only "fixed" targets are skips gets `passed_with_preexisting_failures`, never `passed`. Its PR title says so ("tests skipped, not verified").
- (b) Record the skip reason from the JUnit report. Accept the skip only if that reason doesn't name a symbol or module the patch changes. Otherwise refuse.
- (c) Require at least one claimed target to really pass before any skipped target counts.

**Status: ✅ fixed with option (a), the owner's choice (2026-12-22).**
- The policy records `targets_only_skipped`: true when every fixed target got there by reaching its own skip. Such a run is accepted as `passed_with_preexisting_failures`, never `passed`. A skipped target next to one that really passes still gives `passed`.
- The PR title ends "(tests skipped, not verified)". The PR body adds "**Not verified.** No target test was seen to pass…".
- The investigation page shows the badge "Accepted · targets skipped, not verified" instead of "pre-existing failures remain", plus the same note.
- Tests:
  - the audit's probe (source flag turned off) and field test S1-4 now give `passed_with_preexisting_failures` and `targets_only_skipped`;
  - a skip next to a real fix gives `passed`;
  - the PR title and body (`test_pull_request.py`);
  - the badge and note (`Sections.test.tsx`).

### M2. Gaps in the code-aware redaction

**Where:** `backend/apps/agent_service/redact.py` (`redact_code`, `SECRET_FILE_NAMES`, token patterns).

**What:** `redact_code` (used for tool output, file excerpts, patches and the PR diff) masks secret-named assignments only when the value is quoted, so that ordinary code isn't damaged (field test S1-2). Configuration files aren't code, though, and the hidden-file list misses common ones.

**Probe:**
```
redact_code("database:\n  password: s3cr3tPassw0rd!")       -> unchanged
redact_code("TOKEN = abcdefabcdefabcdef1234")                  -> unchanged
redact("glpat-…") / redact("AIza…")                            -> unchanged (GitLab, Google API keys)
is_secret_file: creds.json, secrets.yaml, service-account.json, .aws/credentials,
                terraform.tfstate, .htpasswd                    -> False
```
(PEM private-key blocks, `sk-…`, `sk-or-…`, `nvapi-…`, GitHub, Slack and AWS access-key IDs are all masked.)

**Impact:**
- A secret committed in a YAML, INI, `.aws/credentials` or tfstate file can reach the model provider and the stored agent records.
- With OpenRouter and NVIDIA keys, that provider may be a third party with its own logging policy (I2).
- It matters less once BuildFix runs only on owner repositories, and more in stage 6B.

**Fix:**
- Choose by file type. For non-Python files (`.yml/.yaml/.ini/.cfg/.toml/.env*/.properties/.json/.conf`), use the full `redact` (unquoted `key: value` and `key = value` with secret-like names). Keep `redact_code` for `.py`.
- Add `secrets.*`, `*credentials*`, `service-account*.json`, `.aws/credentials`, `*.tfstate*`, `.htpasswd`, `*.kdbx` to the hidden files.
- Add the token shapes `glpat-`, `AIza[0-9A-Za-z_-]{35}`, `xox[aprs]-` (Slack is covered), `hf_`, `npm_`, `pypi-`.
- Negative tests for each.

**Status: ✅ fixed.**
- **By file type.** `redact.redact_file(name, text)` uses the code-aware `redact_code` only for source files (`.py`, `.pyi`, `.ipynb`, JS/TS, Go, Rust, Java, C/C++, Ruby, PHP, C#, Swift). Everything else (YAML, INI, TOML, JSON, `.env`, shell, `Procfile`, files without an extension) gets the full `redact`. `read_file`, search hits and file excerpts (`read_excerpt`) now go through it; the final `_cap` still applies `redact_code` to everything.
- **Hidden files.** Also hidden now: names containing `cred`/`creds`/`credentials`/`secret`/`secrets` as a word (never `.py` files, so `test_credentials.py` stays visible), `*service*account*.json`, `*.tfstate*`, `.htpasswd` and `*.kdbx`. The match is case-insensitive.
- **Token shapes.** Added `glpat-`, `AIza…`, `hf_`, `npm_`, `pypi-`, and `sk_live_`/`rk_live_`.
- **Tests:**
  - unquoted secrets in YAML, INI, TOML, shell and `Procfile` are masked in `read_file`, `search_code` and excerpts;
  - Python keeps the code-aware redaction (`tokens = text.split()` unchanged);
  - 10 new hidden names, and 4 ordinary names that stay visible (`test_workspace_and_tools.py`);
  - 6 new token shapes (`test_redact.py`).

---

## Low

### L1. One organization's throttled key can hold the shared agent workers

**Where:** `llm/openai_client.py:194` (`_patiently`), `agent_service/retry_policy.py`, `tasks.py` (reaper), `infra/docker-compose.yml:101` (`--concurrency 2`).

**What:** for OpenRouter and NVIDIA keys, rate limits are waited out with `time.sleep` inside the agent task, for up to `LLM_RATE_LIMIT_WAIT_SECONDS` (default 300, 600 locally). A run that hits the soft time limit counts as transient and is retried automatically up to 3 times, and the reaper retries timed-out runs too. With two worker slots, one organization using a throttled free key can keep both busy for long stretches, delaying every other organization's runs.

**Fix:**
- Before 6B, give each organization at most one worker slot: a per-org lock, or `run_investigation` routed by org.
- Or make the wait non-blocking: on a 429, re-queue the task with a `countdown` instead of sleeping in it.
- Don't count `SoftTimeLimitExceeded` after a rate-limit wait as transient.

**Status: ✅ fixed (per-organization slot).**
- `run_investigation` now takes an organization slot (`agent:organization:<id>:lock`, expiring with the task's hard limit) after the investigation's own lock. If another investigation of the same organization holds it, the task releases its own lock, re-queues itself in 60 s and returns `organization busy`. One organization therefore uses at most one agent worker at a time. Runs waiting for the sandbox hold no worker, so they don't hold the slot either.
- Setting: `BUILDFIX_ONE_AGENT_RUN_PER_ORG` (default on).
- Timeouts stay transient, under the owner's "retry errors only" decision. Their retries now wait for the organization's slot like any other run.
- Tests: `test_one_agent_run_per_organization_at_a_time` and `test_the_per_organization_limit_can_be_turned_off` (`test_entrypoints.py`).

### L2. Parallel tool calls bypass the per-step tool budget

**Where:** `llm/openai_client.py:180` and `llm/chat_client.py` (`calls += len(tool_calls)`).

**What:** the budget is checked before a model turn, but every tool call in that turn runs. A model, or injected text steering it, can ask for dozens of file reads in one turn. Each read is size-capped, but the total isn't, which costs tokens and context.

**Fix:** run at most `max_tool_calls - calls` calls from a turn. Answer the rest with "tool budget used up", or send `parallel_tool_calls=False`.

**Status: ✅ fixed.** In both clients, the calls in a turn run only while the budget lasts. The rest get `ERROR: tool budget used up for this step; answer with what you have.`, because both APIs need an answer for every call, and they are not recorded as tool calls. Tests: `test_parallel_calls_beyond_the_budget_are_not_run` in `test_openai_client.py` and `test_chat_client.py` (4 calls with a budget of 2 → 2 run).

### L3. Two crashes that should be feedback

**Where:**
- `agent_service/edits.py:51`: `read_text(encoding="utf-8")` raises `UnicodeDecodeError` on a binary or Latin-1 file.
- `llm/chat_client.py`: `response.choices[0]` on an empty `choices` list, which some providers return on errors.

**What:** both raise out of the node, and the run ends `failed`. Neither is transient, so no automatic retry follows. The run is lost instead of the model being told "that file isn't text".

**Probe:** an edit to `bin.dat` (`\xff\xfe\x00`) raises `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff`.

**Fix:**
- Catch `UnicodeDecodeError` in `edits_to_patch` and raise `EditError(f"{path} is not a UTF-8 text file")`.
- Treat an empty `choices` list as `LLMError("provider returned no choices")`.

**Status: ✅ fixed.**
- `edits_to_patch` turns a `UnicodeDecodeError` into `EditError("<path> is not a UTF-8 text file; BuildFix can't edit it")`, which goes back to the model as feedback.
- `ChatCompletionsClient` raises `LLMError("<provider> returned no choices")`.
- Tests: `test_an_edit_to_a_file_that_is_not_utf8_is_feedback_not_a_crash` and `test_a_reply_with_no_choices_is_an_llm_error`.

Also noted, no action needed: `edits.py` checks `target.is_symlink()` after `Workspace.resolve()`, which has already followed links, so the check can't fire. Workspaces never contain symlinks (extraction skips them), so this is dead code rather than a hole.

### L4. A retried run and its timed-out worker can overlap

**Where:** `tasks.reap_stuck_investigations` → `services.schedule_auto_retry`; `investigations/status.py` (`transition`, compare-and-swap on `status` only).

**What:** the reaper marks a run `failed` after a period with no progress, and now schedules an automatic retry 30 s later. A worker that was only slow (for example in a 600 s rate-limit wait) is still alive. Its next `transition()` normally fails with `StaleStatus`. If the new run happens to be in the same status at that moment, though, the old worker's change succeeds, because the swap compares the status and not the run number. Not reproduced. The window is narrow.

**Fix:** include `run_number` in the compare-and-swap of `transition()`, and have the agent load the run number at task start.

**Status: ✅ fixed.** Looking closer, the overlap can't happen with the defaults:
- Celery hard-kills an agent task `AGENT_TIMEOUT_SECONDS` + 60 s after it starts (11 minutes by default, 21 locally).
- The reaper waits `STUCK_INVESTIGATION_MINUTES` (30) with no progress.
- A worker waiting for the sandbox holds no task at all.

It could happen only if someone set the stuck threshold below the hard limit. So:
- **Startup check:** `apps/agent_service/checks.py` adds a system check (`buildfix.E001`) that refuses `STUCK_INVESTIGATION_MINUTES × 60 ≤ AGENT_TIMEOUT_SECONDS + 120`.
- **Compare-and-swap:** `transition()` now also compares `run_number`, as defence in depth.

Tests: `test_a_worker_from_an_earlier_run_cannot_move_the_new_run` and `test_the_stuck_threshold_must_outlast_the_agent_hard_limit` (`test_status.py`).

### L5. The GitHub App keeps a permission the code no longer needs

**What:** the Workflows permission was granted to the App on 2026-12-22 for investigation 2. Since audit 1's H3 fix, workflow changes are refused unless `BUILDFIX_ALLOW_WORKFLOW_CHANGES` is set (default off, not set locally). Write tokens ask for Workflows only when a patch needs it. The installation still holds the permission, though, so a bug or a setting change is one step away from using it.

**Fix (owner, on github.com):** remove "Workflows: read & write" from the App until workflow changes are wanted again.

**Status: ⏳ owner action.** This is a GitHub App setting, which only the owner can change: App settings → Permissions → Repository permissions → Workflows → "No access". The installation then has to accept the change. No code change is needed: with the permission gone, a write token that asks for Workflows fails with a clear PR error.

---

## Info

- **I1. The JUnit DTD check misses UTF-16.** The `<!DOCTYPE` / `<!ENTITY` refusal runs on raw bytes, so a UTF-16 report with an internal DTD parses (`status ok`). It's harmless: Python's expat (2.11.0) limits entity amplification, ElementTree never loads external entities, and the repository's code can already write any report it likes. That report is untrusted and strictly checked anyway. Fix if convenient: decode before the check, or refuse a BOM or a non-UTF-8 `encoding=`. **✅ Fixed:** reports that aren't valid UTF-8, contain NUL bytes, or declare another `encoding=` are `malformed`. A UTF-8 BOM is still fine. Tests: `test_non_utf8_reports_are_refused` (UTF-16/-LE/-BE/32) and `test_a_utf8_bom_is_still_fine`.
- **I2. Provider data use.** Repository code, logs and file excerpts go to whichever provider the key belongs to. Free OpenRouter variants (`:free`) are generally served by providers that may log or train on prompts. The key card shows a privacy note. Make it say plainly that free models may retain prompts, and consider letting an organization owner block free variants. **✅ Warning added:** when the chosen model ends in `:free`, the card adds in bold "Free models (:free) may log your prompts, which include your code, and their providers may use them for training." (test in `OpenAIKeyCard.test.tsx`). I didn't build a block on free models: that's a product decision.
- **I3. Hardening odds and ends.**
  - `/api/schema/` is public in production. The repository is public, so this reveals nothing new.
  - `SECURE_HSTS_PRELOAD` is off: the only `check --deploy` warning.
  - pip-audit (356 locked packages): **no known vulnerabilities**.
  - npm audit (all and production): **0**.
  - bandit: no high-severity issues. The two medium-severity ones are already handled: YAML uses `SafeLoader` without aliases, and JUnit XML refuses DTDs and is size-capped. The 8 `/tmp` hits are paths inside the sandbox's private tmpfs.
  - The secret scan of all git history found only test fixtures (`ghp_abc…`, `sk-proj-abc…`, `AKIATEST…`). No secret files are tracked.
  - **Left as is:** the schema reveals nothing that the public repository doesn't. HSTS preload is a one-way commitment for the production domain, to decide at deploy time (Phase 6).

---

## Live checks (local stack)

| Request | Result |
|---|---|
| `/api/llm-keys/`, `/api/llm-keys/1/check/`, `/api/investigations/`, `/api/repositories/` without a session | 403 |
| `/api/internal/sandbox/claim/` without a runner key | 401 |
| `/api/internal/sandbox/jobs/1/result/` | 404 |
| `/admin/` POST without CSRF | 403 (admin is on in dev only; off by default in prod) |
| Response headers | `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: same-origin`, `COOP: same-origin` |

---

## Recommended order

1. **H2** (small, closes an outsider path): fail-closed fork check, bot check on both actors, tests.
2. **H1**: canary tests in the validation run, plus the line filter.
3. **M1**: pick option (a), (b) or (c).
4. **M2**: redaction by file type, more secret files and token shapes.
5. **L5** (owner, on github.com), then **L3**, **L2**, **L4**, **L1** before stage 6B.

---

## Verification

Run at `d7abbe0`. No product code was changed.

| Check | Result |
|---|---|
| ruff, ruff format, mypy --strict | clean (228 source files) |
| Backend, SQLite (`make test`, Docker tests under runc included) | **1610 passed**, 29 skipped |
| Backend, PostgreSQL 16 (throwaway container, `-m "not docker"`) | **1593 passed**, 25 skipped, 21 deselected |
| Docker containment tests under gVisor (`BUILDFIX_TEST_RUNTIME=runsc`) | **21 passed** |
| Frontend (vitest) | **69 passed** |
| pip-audit / npm audit / bandit / git-history secret scan / `check --deploy` | see I3 |

The first gVisor run showed 12 failures and 1 error. That was my mistake: I started it at the same time as a plain `pytest` run that also includes the Docker tests, so the two runs competed for the same sandbox network and proxy. Each suite run alone passes, as shown above.

The findings above are about behaviour the suites don't test yet. Each fix should add the probe shown under its finding as a regression test.

### After remediation (2026-12-22)

| Check | Result |
|---|---|
| ruff, ruff format, mypy --strict | clean (229 source files) |
| `makemigrations --check` | no changes (besides the new `sandbox_service.0006`) |
| Backend, SQLite (`make test`, Docker tests under runc included) | **1685 passed**, 29 skipped |
| Backend, PostgreSQL 16 (`-m "not docker"`) | **1667 passed**, 25 skipped |
| Docker containment tests under gVisor (`make test-docker-runsc`) | **22 passed** (new: the control-test escape test) |
| Frontend: eslint, tsc, vitest | clean, **71 passed** |
| OpenAPI | unchanged |

Each finding's probe is now a regression test. The suites ran one at a time this time. The local stack has the new migration applied and its services restarted, and the sandbox image was rebuilt with the control test.
