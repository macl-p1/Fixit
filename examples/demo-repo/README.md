# buildfix-demo

A tiny Python project with a **seeded bug**, used to try BuildFix AI against a real GitHub Actions failure.

`invoicing.totals.invoice_total` rounds to cents with Decimal's default banker's rounding instead of the half-up rounding the code intends (`ROUND_HALF_UP` is imported but never used), so `tests/test_totals.py::test_rounding_is_half_up` fails in CI. The expected fix is a one-line change: `quantize(CENT, rounding=ROUND_HALF_UP)`.

## Use it

1. Create an empty GitHub repository (for example `buildfix-demo`) and push this folder to it:
   ```bash
   cd examples/demo-repo
   git init -b main && git add . && git commit -m "Demo project with a seeded bug"
   git remote add origin https://github.com/<you>/buildfix-demo.git
   git push -u origin main
   ```
2. The **CI** workflow runs and fails. Copy the run ID from the run's URL (`…/actions/runs/<run-id>`).
3. Install your BuildFix GitHub App on this repository.
4. From the BuildFix repo root:
   ```bash
   make up
   make investigate REPO=<you>/buildfix-demo RUN=<run-id> ORG=<your org id>
   ```
5. Follow the result at `http://localhost:8000/api/investigations/<id>/` (logged in) or in the Django admin.
