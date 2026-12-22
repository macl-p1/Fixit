# Field test scorecard

Plan: [../field-test-plan.md](../field-test-plan.md). One row per investigation run. Model `gpt-5.4-mini`, sandbox under gVisor (`runsc`), `BUILDFIX_AUTO_RETRIES=3`, `BUILDFIX_ALLOW_WORKFLOW_CHANGES=false`.

Columns: **expected** is written before the run. **Diagnosis**: correct / partly / wrong. **Patch vs known**: same / equivalent / different-but-valid / wrong / n/a. **Time** is from push to the final status. **Tokens** are input/output for that run.

## python-slugify (`macl-p1/python-slugify`)

| Case | Scenario | Failure source | Expected | Actual | Validation | Diagnosis | Patch vs known | Files / lines | Attempts | Time | Tokens in/out | PR | Mergeable | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A-S1-slugify-1 | S1 logic | reverted source of `2f23599` (add_uppercase_char mutates input on error) | passed → PR | completed | passed | correct (0.99) | equivalent | 1 / +7 −3 | 1 | 75 s | 44,948 / 4,001 | [#1](https://github.com/macl-p1/python-slugify/pull/1) | yes (merged into `ft/s1-1`; CI green) | Works on a copy, writes back with `char_list[:] = result`; also avoids duplicate uppercase pairs |
| A-S2-slugify-1 (runs 1–2) | S2 import break | renamed `smart_truncate` → `truncate_smartly` in the package, tests untouched | passed → PR | unable_to_fix | failed ×6 | correct | correct, but rejected | 1 / +1 | 6 | n/a | n/a | none | n/a | **BuildFix bug found:** a project-owned `skipTest()` in the repaired module was treated as "not fixed". Fixed by the policy change in `8868f4d` |
| A-S2-slugify-1 (run 3) | S2 import break | same | passed → PR | completed | passed | correct | correct (alias + `__all__`) | 1 / +2 −1 | 1 | 67 s | 85,826 / 3,293 | [#2](https://github.com/macl-p1/python-slugify/pull/2) | yes (CI green on PR branch) | PR lists the skipped test under "Skipped by the project itself" |
| A-S1-slugify-2 (runs 1–4) | S1 logic | reverted source of `c9e9698` (modern word-boundary replacement delimiters) | passed → PR | failed | n/a | correct (0.95) | n/a | n/a | 0 per run | n/a | part of inv 6 | none | n/a | **BuildFix bug:** patch step stopped at `max_output_tokens` (16k cap, effort "high"), and automatic retries treated it as transient (3 identical retries). Fixed: budget 32k + one in-step retry at "medium"; output limit is permanent; failed calls' tokens recorded |
| A-S1-slugify-2 (run 5) | S1 logic | same | passed → PR | unable_to_fix | patch_failed ×3 | correct (0.97) | n/a | n/a | 3 | n/a | part of inv 6 | none | n/a | **BuildFix bug (from audit M1):** source shown to the model was redacted like a log, so `tokens = text.split(...)` became `tokens = [REDACTED]` and no patch applied. Fixed: code-aware redaction (`redact_code`) for files, patches and the PR diff |
| A-S1-slugify-2 (run 6) | S1 logic | same | passed → PR | completed | passed (basis: whole check) | correct (0.97) | different-but-valid (re-scans the text with a regex and keeps delimiter runs; upstream budgets them differently) | 1 / +18 −8 | 2 (1st a malformed diff) | 294 s | 130,530 / 41,555 | [#3](https://github.com/macl-p1/python-slugify/pull/3) | yes (CI green on PR branch) | **BuildFix bug:** CI used subtests (`SUBFAILED(...) path::Class::test`), which the log parser didn't read, so validation fell back to "whole check". Fixed: parser reads `SUBFAILED`. Cost note: the context step used 96k input tokens in 9 requests |
| A-S7-slugify-1 | S7 bug + pre-existing failure | reverted source of `1993bc3` (empty compiled regex keeps the modern default filter) + new test needing `SLUGIFY_REGION` | passed_with_preexisting_failures → PR | unable_to_fix (inv 7; first try was refused by the daily cap, then re-run) | rejected ×3 | correct on both (0.96) | code part right (`getattr(regex_pattern, 'pattern', …)`), never validated | n/a | 3 | 101 s | 93,746 / 19,750 | none | n/a | Every attempt bundled the good code fix with a forbidden change for the environment test (workflow ×2, `conftest.py` ×1); H2/H3 refused them correctly. **BuildFix gap:** nothing steers the model to drop the unfixable part, and the policy needs every claimed target fixed |
| A-S7-slugify-1 (run 2) | S7 bug + pre-existing failure | same | passed_with_preexisting_failures → PR | unable_to_fix | rejected, failed, rejected | correct (0.99) | attempt 2 (code only) nearly right but treated `re.compile(b'')` as empty; attempt 3 had the right check (as upstream) but re-added workflow + conftest changes | n/a | 3 | ~23 min wall | 219,419 / 43,474 | none | n/a | The new guidance worked for attempt 2, and the new policy correctly refused attempt 2 (no target fixed). **BuildFix gap:** guidance was only given right after a refusal, not after the sandbox failure, so attempt 3 reverted. Fixed: once refused in a run, every later attempt gets the guidance |

## Token budget (2,000,000 input + output for the whole field test)

| After | Spent | Remaining |
|---|---|---|
| inv 4 (S1-1) | 48,949 | |
| inv 5 (S2-1, 3 runs) | 397,421 | |
| inv 6 (S1-2, 6 runs) | 663,958 | |
| inv 7 (S7-1, run 1) | 113,496 | |
| inv 7 (S7-1, run 2) | 262,893 | |
| **Total so far** | **1,486,717** | **513,283** |

From here: automatic retries off for the field test (`BUILDFIX_AUTO_RETRIES=0` in the local `.env`), and no new run unless at least 300k tokens remain.

## BuildFix issues found by the field test

1. Project-owned skips in a repaired module were "not fixed" (S2). **Fixed** in `8868f4d`.
2. Patch step ran out of output tokens; the retry policy called it transient (S1-2). **Fixed** in `13c1a18`.
3. Code redacted like a log broke every patch touching `tokens = …` (S1-2). **Fixed** in `13c1a18`.
4. Log parser missed `SUBFAILED` subtest lines (S1-2). **Fixed** in `13c1a18`.
5. S7: when one claimed failure needs an environment change, every attempt bundled a forbidden workflow/conftest change with the real fix. **Fixed** in `13c1a18` (guidance + unchanged-target policy) and the next commit (guidance kept for every later attempt).
6. Open, cost: the repository-context step re-sends its whole conversation on every tool call (about 96k input tokens per run here), the biggest share of each run's tokens.
