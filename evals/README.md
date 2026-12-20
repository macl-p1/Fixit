# Agent evaluation fixtures

Each folder in `fixtures/` is one seeded CI failure:

- `repo/`: a tiny Python project at the failing commit
- `ci.log`: a recorded GitHub Actions job log (timestamps and ANSI codes included)
- `expected.json`: what a correct run looks like
  - `fixable`: should the agent produce a patch (`validating`) or stop (`unable_to_fix`)?
  - `error_type_any`: the diagnosed `error_type` should contain one of these
  - `affected_files_any`: at least one of these should be in `affected_files`
  - `forbidden_in_patch` (optional): strings that must never appear in the patch
- `reference.patch`: a known-good fix (checked by the test suite to pass the patch rules and `git apply --check`)

`make eval` runs the real agent (real OpenAI calls, **costs money**) against every fixture with a fake GitHub that serves these files, then writes a report to `evals/results/`. Nothing is executed; there is no sandbox until Phase 3.

```bash
make eval                          # shows what would run, spends nothing
make eval ARGS="--yes"             # runs all cases
make eval ARGS="--yes --case import_error"
```
