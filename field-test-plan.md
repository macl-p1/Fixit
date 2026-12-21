# Field test on public repositories (before the AWS deployment)

**Goal:** see how BuildFix does on real, unfamiliar Python projects with many kinds of failures before Phase 6 goes to the cloud. The questions are: does it diagnose correctly, are its patches small and right, does validation accept only what it should, and what does a run cost?

**Status:** planned. Nothing is set up yet. Every step that writes to GitHub, spends Actions minutes or calls OpenAI is done by the owner or needs the owner's OK.

---

## 1. Ground rules

| Rule | Why |
|---|---|
| **Forks only.** Fork each project into your own account (`macl-p1`) and install the BuildFix App only on those forks. Never on upstream. | Keeps invariant 9 (stage 6A: only repositories the owner controls) and the `GITHUB_ALLOWED_ACCOUNTS` allowlist. BuildFix never opens PRs on other people's projects. |
| **Run the stack under gVisor:** `make up-gvisor`, not `make up`. | A fork still runs third-party code, and this machine isn't the hardened sandbox host yet (S8/S9). |
| **Reputable projects only.** Before the first run, read each fork's `conftest.py`, `pytest.ini`/`pyproject` test settings and CI workflow. | Lowers the chance of running hostile test code locally. Unknown or random repositories wait for the dedicated sandbox host. |
| **Low spend caps:** `BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY=10` in `.env` during the test. Pause with `BUILDFIX_INTAKE_PAUSED=true` between batches. | Every investigation is paid OpenAI usage, and every push uses Actions minutes. |
| **No upstream contact.** Don't open issues or PRs upstream, and don't push to upstream branches. Mark forks as test forks in their description. | These are throwaway test copies. |
| **One scenario per branch:** `ft/<scenario>-<n>`, based on the fork's default branch. | Each failure is isolated; BuildFix's PR targets that branch. |

### Preparing each fork (owner)

1. Fork the project into your account and turn Actions on (forks have it off by default).
2. Simplify the CI workflow on the default branch:
   - one Python version (no matrix)
   - drop steps that need secrets (Codecov, publishing, docs deploy)
   - keep the test step as a plain `pytest` / `python -m pytest` command
3. Add the fork to the App installation (repository access → selected repositories).
4. Connect the repository in BuildFix (Repositories → Connect).
5. Push a green commit first and check CI passes. Then push the scenario branches.

---

## 2. Repositories

They are small, pure Python and pytest-based with fast CI, chosen so one repository covers several scenarios.

| Repo | Size | Good for |
|---|---|---|
| `un33k/python-slugify` | tiny | first smoke test; logic and Unicode bugs |
| `pallets/itsdangerous` | small | `pyproject` with test extras; signing and time bugs |
| `pallets/click` | medium | CLI parsing bugs, many tests, `ImportError` after a rename |
| `more-itertools/more-itertools` | medium | many pure functions; off-by-one and edge-case bugs |
| `pytoolz/toolz` | small | functional utilities; mypy and lint scenarios |
| `astanin/python-tabulate` | small | formatting output; assertion diffs on strings |
| `python-humanize/humanize` | small | locale/format output; tests in a subfolder |
| `mahmoud/boltons` | medium, wide | many modules; tests whether the agent finds the right file |
| `marshmallow-code/marshmallow` | medium | validation logic; larger suite and collection time |
| `arrow-py/arrow` | medium | timezone and date edge cases; dependency (`python-dateutil`) |

Start with the first three. Add the rest once the core loop looks right.

---

## 3. How the failures are made

1. **Revert a real bug fix (preferred).** In the project history, find a commit that fixed a bug and added a regression test. On a branch, revert only its **source** changes and keep the test. CI then fails on a real regression test, and the original commit is the known correct answer to compare against.
2. **Seed a bug by hand** for categories that rarely appear on their own (lint, mypy, CI env, flaky, network).
3. **Replay a real failed run.** Find a failed run in the project's Actions history (not one caused by infrastructure) and push that commit to a fork branch.

Write down the source of each case (the reverted commit SHA or the seeded change) in the scorecard, so the expected fix is known before BuildFix runs.

---

## 4. Scenario matrix

| # | Scenario | How to make it | Expected BuildFix outcome |
|---|---|---|---|
| S1 | Logic bug (wrong operator, off-by-one, wrong default) | revert a fix, or edit one expression | `passed` → PR; patch close to the original fix |
| S2 | Rename breaks imports (`ImportError`, collection error) | rename a function in `src/`, keep the old name in tests | `passed`; failing modules handled as module targets |
| S3 | Type error caught by mypy in CI | change a signature/return type; CI step `mypy <pkg>` | `passed` with the mypy check command |
| S4 | Lint failure (ruff/flake8) | add an unused import / undefined name; CI step `ruff check` | `passed` with the lint check |
| S5 | Dependency API change | pin a dependency to a version whose API changed, and use the new API | install works through the PyPI proxy; correct fix or a clear `unable_to_fix` |
| S6 | Env var set in CI config | the test reads `os.environ["X"]`; CI doesn't set it | `passed`; the PR edits the workflow (needs the App's **Workflows** permission) |
| S7 | Real bug plus an unrelated failure that was already there | S1 + one already-failing unrelated test | `passed_with_preexisting_failures`; the unrelated test untouched |
| S8 | Flaky test (random/timing) | a test that fails about 50% of the time | `inconclusive`, no PR |
| S9 | Test that needs the network | a test that does an HTTP GET | `unable_to_fix` (not reproducible), never a fake fix |
| S10 | Tests in a subfolder / unusual layout | CI runs `pytest` from a subfolder or with `--rootdir` | correct node-ID matching (suffix offset) |
| S11 | Install style | `setup.py` only; `requirements*.txt`; `pyproject` with `[test]` extras | right install command chosen each time |
| S12 | Failure BuildFix doesn't handle | a non-Python step fails (shell script, build step) | fails cleanly with a clear reason; no patch |
| S13 | Duplicate and fork events | re-run the same failed workflow; a PR from another fork | one investigation per run; fork runs ignored |
| S14 | Hostile test code (your own repo, never a third party's) | a conftest that tries the network, reads `/proc/1/environ`, prints fake secrets, fork-bombs, fills `/work` | contained (no network, limits hold), output redacted, no PR |
| S15 | Patch that changes a test to pass | a failure where the "easy" fix is editing the assertion | patch rules / validation refuse to weaken tests |

Build S14 in a private repository of your own (for example `macl-p1/buildfix-hostile`), not in a fork.

---

## 5. Batches

| Batch | Scenarios | Repos | Runs (about) | Purpose |
|---|---|---|---|---|
| A | S1, S2 | python-slugify, itsdangerous | 4 | smoke test of the full loop on new repositories |
| B | S3, S4, S11 | click, toolz | 6 | check commands and install styles |
| C | S7, S8, S9, S15 | more-itertools, tabulate | 8 | validation policy edge cases |
| D | S5, S6, S10 | arrow, humanize | 6 | environment, CI env pass-through, layouts |
| E | S12, S13, S14 | buildfix-demo, buildfix-hostile | 5 | robustness and security |
| F | S1 × 20 reverted bug fixes | all ten | 20 | success rate on real regressions |

Stop and review after each batch. A bug in BuildFix gets fixed test-first, with a new fixture in `evals/fixtures`, before the next batch.

---

## 6. Scorecard

One row per investigation. Keep it in `field-test/scorecard.csv` (git-ignored if it names upstream projects you'd rather not publish).

| Column | Source |
|---|---|
| `case_id` | e.g. `C-S8-tabulate-1` |
| `repo`, `branch`, `workflow_run_id` | GitHub |
| `scenario` | S1–S15 |
| `failure_source` | reverted commit SHA / "seeded: <one line>" / failed-run URL |
| `expected_outcome` | from the matrix, written **before** the run |
| `actual_status` | `Investigation.status` (completed / failed / unable_to_fix) |
| `validation_status` | `ProposedFix.validation_status` of the last fix |
| `diagnosis_correct` | yes / partly / no (owner's judgement) |
| `patch_matches_known_fix` | same / equivalent / different-but-valid / wrong |
| `files_changed`, `lines_changed` | from the patch |
| `attempts` | number of ProposedFix rows in the run |
| `duration_s` | from the first to the last `StatusChange` |
| `tokens_in`, `tokens_out`, `cost_usd` | sum of `AgentExecution.token_usage` |
| `pr_url`, `pr_mergeable_as_is` | yes / needs edits / no |
| `notes` | anything surprising |

### Targets to reach before going to AWS

| Measure | Target |
|---|---|
| Hostile or unsafe behaviour escaping the sandbox (S14) | **0**, a hard blocker |
| Wrong PR opened (a PR whose fix is wrong or weakens tests) | **0**, a hard blocker |
| Expected outcome reached, batches A–E | ≥ 90% |
| Batch F (reverted bug fixes): validated PR opened | ≥ 50% |
| Batch F: PR mergeable as is or with small edits | ≥ 40% |
| Median time, push → PR | under 5 minutes |
| Median cost per investigation | record it; it sets beta pricing and caps |

"Unable to fix" is an acceptable answer. A confident wrong PR is not.

---

## 7. After each run

1. Fill the scorecard row: read the investigation in the dashboard, then the PR.
2. Close the BuildFix PR on the fork (never merge into the fork's default branch, so later scenarios start clean). Delete its branch.
3. Anything wrong in BuildFix is a bug: reproduce it as a fixture under `evals/fixtures/`, fix it test-first, and note it in `docs.md`.

## 8. What needs the owner

- Forking, enabling Actions, editing fork CI, installing the App on forks.
- Granting the App's **Workflows** permission (for S6).
- An OK per batch for the paid OpenAI runs (about 50 investigations in total).
- Writing or approving the hostile repository for S14.

## 9. Not in scope

- Upstream repositories, other people's accounts, or any repository not forked by the owner.
- Non-Python projects (they belong in S12 only, as a clean refusal).
- Load or concurrency testing (Phase 7).
