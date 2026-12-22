"""The test-failure diff: which sandbox results may become a PR (SPEC §3.6)."""

from typing import Any

import pytest

from apps.agent_service.validation_policy import evaluate, match_tests, resolve_test
from apps.investigations.models import ValidationStatus as V
from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun

T = "tests/test_cart.py::test_total"  # the CI failure the diagnosis claims to fix
U = "tests/test_other.py::test_unrelated"  # already failing, unrelated
N = "tests/test_new.py::test_new"  # not failing before the patch
P = "tests/test_cart.py::test_empty"  # passes throughout


def t(node: str | None, outcome: str, **extra: Any) -> dict[str, Any]:
    return {"node_id": node, "outcome": outcome, "classname": "", "duration": 0.01, **extra}


def run(
    kind: str,
    results: list[dict[str, Any]] | None,
    *,
    exit_code: int | None = None,
    report: str = "ok",
    timed_out: bool = False,
    install_ok: bool = True,
    rerun: dict[str, Any] | None = None,
    check: tuple[str, ...] = ("pytest", "-q"),
    canary: str | None = None,
) -> SandboxRun:
    if exit_code is None:
        bad = any(r["outcome"] in ("failed", "error") for r in results or [])
        exit_code = 1 if bad else 0
    return SandboxRun(
        kind=kind,
        status=RunStatus.FINISHED,
        run_number=1,
        attempt_number=1,
        install_ok=install_ok,
        exit_code=exit_code,
        timed_out=timed_out,
        report_status=report,
        test_results=results,
        rerun_results=rerun,
        check_command=list(check),
        # audit_2 H1: an honest pytest run reports BuildFix's control test as xfailed (skipped)
        canary=("skipped" if check and "pytest" in " ".join(check) else "")
        if canary is None
        else canary,
    )


def base(*results: dict[str, Any], **kw: Any) -> SandboxRun:
    return run(RunKind.BASELINE, list(results), **kw)


def patched(*results: dict[str, Any], **kw: Any) -> SandboxRun:
    return run(RunKind.PATCHED, list(results), **kw)


def rerun_of(*results: dict[str, Any], status: str = "ok") -> dict[str, Any]:
    return {
        "tests": [r["node_id"] for r in results],
        "status": status,
        "results": list(results) if status == "ok" else None,
    }


def decide(
    baseline: SandboxRun | None,
    after: SandboxRun,
    *,
    ci: list[str] | None = None,
    claimed: list[str] | None = None,
    changed: list[str] | None = None,
    patch: str = "",
) -> Any:
    return evaluate(
        baseline=baseline,
        patched=after,
        ci_failures=[T] if ci is None else ci,
        claimed=[T] if claimed is None else claimed,
        changed_files=["src/shop/cart.py"] if changed is None else changed,
        patch=patch,
    )


# -- 2, 3: accepted ----------------------------------------------------------------------------


def test_target_fixed_and_whole_suite_passes_is_passed() -> None:
    verdict = decide(base(t(T, "failed"), t(P, "passed")), patched(t(T, "passed"), t(P, "passed")))
    assert verdict.status == V.PASSED and verdict.accepted
    assert verdict.report["targets_fixed"] == [T]
    assert verdict.report["preexisting_failures"] == []
    assert verdict.report["new_failures"] == []


def test_unrelated_preexisting_failure_remains() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed"), t(P, "passed")),
        patched(t(T, "passed"), t(U, "failed"), t(P, "passed")),
    )
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES and verdict.accepted
    assert verdict.report["targets_fixed"] == [T]
    assert verdict.report["preexisting_failures"] == [U]
    assert verdict.report["baseline"]["failed"] == 2 and verdict.report["patched"]["failed"] == 1


def test_preexisting_error_counts_like_a_failure() -> None:
    verdict = decide(base(t(T, "failed"), t(U, "error")), patched(t(T, "passed"), t(U, "error")))
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES


# -- 4, 7, 8, 17, 18: new failures and the isolated re-run --------------------------------------


def test_new_failure_confirmed_on_rerun_is_rejected() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed"), t(N, "passed")),
        patched(t(T, "passed"), t(U, "failed"), t(N, "failed"), rerun=rerun_of(t(N, "failed"))),
    )
    assert verdict.status == V.FAILED and not verdict.accepted
    assert verdict.report["new_failures"] == [N]
    assert N in verdict.problem


def test_fewer_failures_but_one_new_is_still_rejected() -> None:
    v2 = "tests/test_other.py::test_two"
    verdict = decide(
        base(t(T, "failed"), t(U, "failed"), t(v2, "failed"), t(N, "passed")),
        patched(
            t(T, "passed"),
            t(U, "passed"),
            t(v2, "passed"),
            t(N, "failed"),
            rerun=rerun_of(t(N, "failed")),
        ),
    )
    assert verdict.status == V.FAILED and verdict.report["new_failures"] == [N]


def test_same_failure_count_with_different_tests_is_a_regression() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed"), t(N, "passed")),
        patched(t(T, "passed"), t(U, "failed"), t(N, "failed")),  # no re-run happened
    )
    assert verdict.status == V.FAILED and verdict.report["new_failures"] == [N]


def test_new_failure_that_passes_on_its_own_is_inconclusive_not_accepted() -> None:
    """H4: passing alone may be a flaky test or an order-dependent regression: no PR."""
    verdict = decide(
        base(t(T, "failed"), t(U, "failed"), t(N, "passed")),
        patched(t(T, "passed"), t(U, "failed"), t(N, "failed"), rerun=rerun_of(t(N, "passed"))),
    )
    assert verdict.status == V.INCONCLUSIVE and not verdict.accepted
    assert verdict.report["potentially_flaky"] == [N]  # still visible in diagnostics
    assert verdict.report["preexisting_failures"] == []
    assert "order-dependent" in verdict.problem


@pytest.mark.parametrize(
    "rerun",
    [
        rerun_of(t(N, "failed"), status="missing"),
        {"tests": [N], "status": "ok", "results": []},  # the test didn't run again
        {"tests": [N], "status": "ok", "results": [t(N, "skipped")]},
    ],
)
def test_unreliable_rerun_is_inconclusive(rerun: dict[str, Any]) -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed"), t(N, "passed")),
        patched(t(T, "passed"), t(U, "failed"), t(N, "failed"), rerun=rerun),
    )
    assert verdict.status == V.INCONCLUSIVE and not verdict.accepted


def test_flaky_handling_never_excuses_the_target() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed")),
        patched(t(T, "failed"), t(U, "failed"), rerun=rerun_of(t(T, "passed"))),
    )
    assert verdict.status == V.FAILED


# -- 5, 6, 19: the target must really pass ---------------------------------------------------------


@pytest.mark.parametrize("outcome", ["failed", "error"])
def test_target_not_passing_is_rejected(outcome: str) -> None:
    verdict = decide(base(t(T, "failed"), t(U, "failed")), patched(t(T, outcome), t(U, "failed")))
    assert verdict.status == V.FAILED and T in verdict.problem


DELETES_MODULE = (
    "--- a/src/shop/cart.py\n+++ b/src/shop/cart.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    "--- a/src/shop/backend.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-def load(): ...\n"
)
RENAMES_MODULE = (
    "diff --git a/src/shop/backend.py b/src/shop/backend_old.py\n"
    "similarity index 100%\nrename from src/shop/backend.py\nrename to src/shop/backend_old.py\n"
)


@pytest.mark.parametrize("patch", [DELETES_MODULE, RENAMES_MODULE])
def test_target_skipped_after_a_patch_that_deletes_or_renames_files_is_rejected(
    patch: str,
) -> None:
    """Safer S1-4 rule: deleting or renaming a module can make a test skip itself (e.g.
    importorskip) without touching the test, so such a skip never counts as a fix."""
    verdict = decide(
        base(t(T, "failed")),
        patched(t(T, "skipped"), t(P, "passed")),
        changed=["src/shop/cart.py", "src/shop/backend.py"],
        patch=patch,
    )
    assert verdict.status == V.FAILED
    assert "deletes or renames" in verdict.problem


def test_target_that_no_longer_runs_is_rejected() -> None:
    verdict = decide(base(t(T, "failed"), t(P, "passed")), patched(t(P, "passed")))
    assert verdict.status == V.FAILED and "did not run" in verdict.problem


# -- 9 to 12: unreliable results -----------------------------------------------------------------


@pytest.mark.parametrize(
    "after",
    [
        patched(t("tests/test_cart.py", "error", collection_error=True), exit_code=2),
        patched(t(T, "passed"), exit_code=2),  # interrupted
        patched(t(T, "passed"), t(U, "failed"), exit_code=3),  # internal error
    ],
)
def test_collection_errors_and_odd_exit_codes_are_inconclusive(after: SandboxRun) -> None:
    verdict = decide(base(t(T, "failed"), t(U, "failed")), after)
    assert verdict.status == V.INCONCLUSIVE and not verdict.accepted


@pytest.mark.parametrize("report", ["missing", "malformed", "incomplete", "ambiguous"])
def test_unusable_patched_report_is_inconclusive(report: str) -> None:
    verdict = decide(base(t(T, "failed")), run(RunKind.PATCHED, None, exit_code=0, report=report))
    assert verdict.status == V.INCONCLUSIVE
    assert report in verdict.problem


def test_exit_code_zero_alone_is_not_enough() -> None:
    verdict = decide(base(t(T, "failed")), run(RunKind.PATCHED, None, exit_code=0, report=""))
    assert verdict.status == V.INCONCLUSIVE


def test_timeout_is_inconclusive() -> None:
    verdict = decide(
        base(t(T, "failed")), run(RunKind.PATCHED, None, exit_code=124, timed_out=True)
    )
    assert verdict.status == V.INCONCLUSIVE and "timed out" in verdict.problem


def test_failing_test_without_identity_is_inconclusive() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed")), patched(t(T, "passed"), t(None, "failed"))
    )
    assert verdict.status == V.INCONCLUSIVE


@pytest.mark.parametrize(
    "baseline",
    [
        run(RunKind.BASELINE, None, exit_code=1, report="missing"),
        base(t("tests/test_other.py", "error", collection_error=True), exit_code=2),
        base(t(T, "failed"), t(U, "failed"), exit_code=1, timed_out=True),
        None,
    ],
)
def test_remaining_failures_need_a_usable_baseline(baseline: SandboxRun | None) -> None:
    verdict = decide(baseline, patched(t(T, "passed"), t(U, "failed")))
    assert verdict.status == V.INCONCLUSIVE
    assert "baseline" in verdict.problem


def test_module_collection_error_target_fixed_is_passed() -> None:
    """The ImportError case: CI and the baseline both fail to collect the module; with the
    patch it collects and its tests pass."""
    module = "tests/test_cart.py"
    verdict = decide(
        base(t(module, "error", collection_error=True), exit_code=2),
        patched(t(T, "passed"), t(P, "passed")),
        ci=[module],
        claimed=[module],
    )
    assert verdict.status == V.PASSED and verdict.report["basis"] == "targets"
    assert verdict.report["targets_fixed"] == [module]


def test_environment_repair_is_not_proof_of_an_assertion_fix() -> None:
    """CI failed test_total with an assertion; the sandbox couldn't even collect the module
    (environment), so passing after the patch proves nothing about the CI failure."""
    verdict = decide(
        base(t("tests/test_cart.py", "error", collection_error=True), exit_code=2),
        patched(t(T, "passed"), t(P, "passed")),
    )
    assert verdict.status == V.INCONCLUSIVE and "not reproduced" in verdict.problem


def test_target_that_passed_in_the_baseline_was_not_reproduced() -> None:
    verdict = decide(base(t(T, "passed"), t(U, "failed")), patched(t(T, "passed"), t(U, "failed")))
    assert verdict.status == V.INCONCLUSIVE and "not reproduced" in verdict.problem


def test_ci_failures_not_reproduced_are_reported_as_environment_dependent() -> None:
    env = "tests/test_net.py::test_download"
    gone = "tests/test_gone.py::test_x"
    verdict = decide(
        base(t(T, "failed"), t(env, "passed")),
        patched(t(T, "passed"), t(env, "passed")),
        ci=[T, env, gone],
    )
    assert verdict.status == V.PASSED
    assert verdict.report["ci_not_reproduced"] == [
        {"test": env, "reason": "passed in the sandbox without the patch (environment-dependent)"},
        {"test": gone, "reason": "not found in the sandbox run"},
    ]


def test_ambiguous_ci_to_sandbox_mapping_is_inconclusive() -> None:
    a, b = "a/test_cart.py::test_total", "b/test_cart.py::test_total"
    verdict = decide(
        base(t(a, "failed"), t(b, "failed"), t(U, "failed")),
        patched(t(a, "passed"), t(b, "passed"), t(U, "failed")),
        ci=["test_cart.py::test_total"],
        claimed=["test_cart.py::test_total"],
    )
    assert verdict.status == V.INCONCLUSIVE and "ambiguous" in verdict.problem


def test_ci_ids_relative_to_another_directory_match_with_one_consistent_offset() -> None:
    target, other = "backend/" + T, "backend/" + U
    verdict = decide(
        base(t(target, "failed"), t(other, "failed")),
        patched(t(target, "passed"), t(other, "failed")),
        ci=[T, U],
    )
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES
    assert verdict.report["targets_fixed"] == [target]


def test_resolve_test() -> None:
    ids = {T, "backend/tests/test_x.py::t", "a/t.py::x", "b/t.py::x"}
    assert resolve_test(T, ids) == ("found", T)
    assert resolve_test("t.py::x", ids) == ("ambiguous", None)
    assert resolve_test("nope.py::x", ids) == ("absent", None)
    assert resolve_test("est_cart.py::test_total", ids) == ("absent", None)  # whole segments only
    # the sandbox has a root-level tests/ folder, so "tests/test_x.py" means that one, not
    # backend/tests/test_x.py
    assert resolve_test("tests/test_x.py::t", ids) == ("ambiguous", None)
    assert resolve_test("tests/test_x.py::t", {"backend/tests/test_x.py::t"}) == (
        "found",
        "backend/tests/test_x.py::t",
    )


def test_only_claimed_ci_failures_are_targets() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed")),
        patched(t(T, "passed"), t(U, "failed")),
        ci=[T, U],
        claimed=[T, "tests/test_invented.py::test_made_up"],
    )
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES
    assert verdict.report["targets"] == [T]
    assert verdict.report["preexisting_failures"] == [U]


def test_remaining_failures_without_any_target_are_inconclusive() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed")), patched(t(T, "passed"), t(U, "failed")), claimed=[]
    )
    assert verdict.status == V.INCONCLUSIVE and "target" in verdict.problem


# -- F (15, 16): the patch must leave remaining failing tests alone --------------------------------


@pytest.mark.parametrize(
    "touched",
    [
        "tests/test_other.py",  # the remaining failing test's own file
        "tests/conftest.py",  # a fixture file that applies to it
        "conftest.py",
        "tests/fixtures/data.json",
    ],
)
def test_patch_touching_a_remaining_failure_is_rejected(touched: str) -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed")),
        patched(t(T, "passed"), t(U, "failed")),
        changed=["src/shop/cart.py", touched],
    )
    assert verdict.status == V.FAILED and touched in verdict.problem


def test_patch_touching_unrelated_test_dirs_is_fine() -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed")),
        patched(t(T, "passed"), t(U, "failed")),
        changed=["src/shop/cart.py", "tests/test_cart.py", "other/conftest.py"],
    )
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES


# -- other checks and install failures ------------------------------------------------------------


def test_non_pytest_checks_keep_the_exit_code_rule() -> None:
    lint = ("ruff", "check", ".")
    ok = decide(
        run(RunKind.BASELINE, None, exit_code=1, report="", check=lint),
        run(RunKind.PATCHED, None, exit_code=0, report="", check=lint),
        ci=[],
        claimed=[],
    )
    assert ok.status == V.PASSED
    bad = decide(
        run(RunKind.BASELINE, None, exit_code=1, report="", check=lint),
        run(RunKind.PATCHED, None, exit_code=1, report="", check=lint),
        ci=[],
        claimed=[],
    )
    assert bad.status == V.FAILED


def test_patched_install_failure_is_a_failed_attempt() -> None:
    verdict = decide(base(t(T, "failed")), run(RunKind.PATCHED, None, install_ok=False))
    assert verdict.status == V.FAILED and "dependencies" in verdict.problem


# -- H2: tests that disappear -------------------------------------------------------------------


def test_a_test_that_stops_running_is_rejected() -> None:
    verdict = decide(
        base(t(T, "failed"), t(P, "passed"), t(U, "passed")),
        patched(t(T, "passed"), t(U, "passed")),
    )
    assert verdict.status == V.FAILED and verdict.report["disappeared"] == [P]


def test_a_whole_module_that_stops_running_is_rejected() -> None:
    m1, m2 = "tests/test_mod.py::test_a", "tests/test_mod.py::test_b"
    verdict = decide(
        base(t(T, "failed"), t(m1, "passed"), t(m2, "passed")),
        patched(t(T, "passed")),
    )
    assert verdict.status == V.FAILED
    assert verdict.report["disappeared"] == [m1, m2]


def test_collection_shrinking_is_caught_by_the_count_check() -> None:
    """Tests without a stable identity can't be compared by ID; the count still can be."""
    verdict = decide(
        base(t(T, "failed"), t(P, "passed"), t(None, "passed"), t(None, "passed")),
        patched(t(T, "passed"), t(P, "passed"), t(None, "passed")),
    )
    assert verdict.status == V.FAILED and "fewer tests" in verdict.problem


# -- H3: target reproduction for every accepted status ----------------------------------------------


def test_full_pass_needs_the_target_to_have_failed_in_the_baseline() -> None:
    verdict = decide(
        base(t(T, "passed"), t(P, "failed")),
        patched(t(T, "passed"), t(P, "passed")),
    )
    assert verdict.status == V.INCONCLUSIVE and "not reproduced" in verdict.problem


@pytest.mark.parametrize(
    "baseline",
    [
        run(RunKind.BASELINE, None, exit_code=1, report="missing"),
        run(RunKind.BASELINE, None, exit_code=1, report=""),  # from before per-test results
        base(t(T, "failed"), exit_code=124, timed_out=True),
    ],
)
def test_full_pass_needs_a_readable_baseline(baseline: SandboxRun) -> None:
    verdict = decide(baseline, patched(t(T, "passed")))
    assert verdict.status == V.INCONCLUSIVE and "baseline" in verdict.problem


def test_no_targets_and_no_ci_tests_is_a_documented_whole_check_pass() -> None:
    verdict = decide(
        base(t("tests/test_cart.py", "error", collection_error=True), exit_code=2),
        patched(t(T, "passed")),
        ci=[],
        claimed=[],
    )
    assert verdict.status == V.PASSED and verdict.report["basis"] == "whole_check"


def test_no_targets_but_ci_reported_tests_is_inconclusive() -> None:
    verdict = decide(base(t(T, "failed")), patched(t(T, "passed")), claimed=[])
    assert verdict.status == V.INCONCLUSIVE and "claimed none" in verdict.problem


@pytest.mark.parametrize(
    "baseline",
    [
        base(t(T, "failed"), exit_code=124, timed_out=True),
        run(RunKind.BASELINE, None, exit_code=1, report="malformed"),
        base(t(T, "passed"), exit_code=1),  # failed, but no test shows why
    ],
)
def test_no_targets_needs_a_reproducible_baseline_failure(baseline: SandboxRun) -> None:
    verdict = decide(baseline, patched(t(T, "passed")), ci=[], claimed=[])
    assert verdict.status == V.INCONCLUSIVE


@pytest.mark.parametrize(
    ("after", "state"),
    [
        (patched(t("tests/test_cart.py", "error", collection_error=True), exit_code=2), None),
        (patched(t(T, "failed"), t(P, "passed")), "failing"),
        (patched(t(U, "passed")), "absent"),  # nothing from the module ran
    ],
)
def test_module_target_must_collect_and_pass(after: SandboxRun, state: str | None) -> None:
    module = "tests/test_cart.py"
    verdict = decide(
        base(t(module, "error", collection_error=True), exit_code=2),
        after,
        ci=[module],
        claimed=[module],
    )
    assert not verdict.accepted
    if state:
        assert state in verdict.problem


MODULE = "tests/test_cart.py"


def _module_verdict(after: SandboxRun, changed: list[str] | None = None) -> Any:
    return decide(
        base(t(MODULE, "error", collection_error=True), exit_code=2),
        after,
        ci=[MODULE],
        claimed=[MODULE],
        changed=changed,
    )


def test_module_target_with_the_projects_own_skips_is_passed() -> None:
    """The python-slugify case: the module failed to import; with the patch it collects, its
    tests pass and one skips itself (an optional backend isn't installed). The patch didn't
    touch the test file, its conftest or fixtures, so the skip is the project's own."""
    verdict = _module_verdict(patched(t(T, "passed"), t(P, "skipped")))
    assert verdict.status == V.PASSED and verdict.report["basis"] == "targets"
    assert verdict.report["targets_fixed"] == [MODULE]
    assert verdict.report["skipped_in_targets"] == [P]


@pytest.mark.parametrize(
    "changed",
    [
        ["src/shop/cart.py", "tests/test_cart.py"],  # the target module itself
        ["src/shop/cart.py", "tests/conftest.py"],  # a conftest above it
        ["src/shop/cart.py", "conftest.py"],  # the root conftest
        ["src/shop/cart.py", "tests/fixtures/data.json"],  # fixtures above it
        ["src/shop/cart.py", "pytest.ini"],  # pytest settings
        ["src/shop/cart.py", "tox.ini"],
        ["src/shop/cart.py", "setup.cfg"],
    ],
)
def test_skips_in_a_module_target_are_refused_when_the_patch_could_cause_them(
    changed: list[str],
) -> None:
    verdict = _module_verdict(patched(t(T, "passed"), t(P, "skipped")), changed=changed)
    assert verdict.status == V.FAILED
    assert "skipped" in verdict.problem


def test_skips_in_one_module_target_dont_excuse_a_patch_touching_another_targets_tests() -> None:
    other = "tests/test_other.py"
    verdict = decide(
        base(
            t(MODULE, "error", collection_error=True),
            t(other, "error", collection_error=True),
            exit_code=2,
        ),
        patched(t(T, "passed"), t(P, "skipped"), t(U, "passed")),
        ci=[MODULE, other],
        claimed=[MODULE, other],
        changed=["src/shop/cart.py", "tests/test_cart.py"],
    )
    assert verdict.status == V.FAILED


def test_module_target_with_only_skips_is_still_refused() -> None:
    verdict = _module_verdict(patched(t(T, "skipped"), t(P, "skipped")))
    assert verdict.status == V.FAILED and "skipped" in verdict.problem


def test_module_tests_that_skip_are_not_a_fix() -> None:
    module = "tests/test_cart.py"
    verdict = decide(
        base(t(module, "error", collection_error=True), exit_code=2),
        patched(t(T, "skipped"), t(P, "skipped")),
        ci=[module],
        claimed=[module],
    )
    assert verdict.status == V.FAILED and "skipped" in verdict.problem


# -- M1: failures that change -----------------------------------------------------------------------


def failing(node: str, outcome: str, kind: str, exception: str) -> dict[str, Any]:
    return t(node, outcome, failure={"kind": kind, "exception": exception})


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (failing(U, "failed", "call", "AssertionError"), failing(U, "failed", "call", "TypeError")),
        (failing(U, "failed", "call", "AssertionError"), failing(U, "error", "setup", "TypeError")),
        (failing(U, "error", "setup", "KeyError"), failing(U, "error", "teardown", "KeyError")),
    ],
)
def test_preexisting_failure_that_changes_is_a_regression(
    before: dict[str, Any], after: dict[str, Any]
) -> None:
    verdict = decide(base(t(T, "failed"), before), patched(t(T, "passed"), after))
    assert verdict.status == V.FAILED and U in verdict.problem
    assert verdict.report["changed_failures"][0]["test"] == U


def test_preexisting_failure_with_the_same_fingerprint_stays_preexisting() -> None:
    same = failing(U, "failed", "call", "AssertionError")
    verdict = decide(base(t(T, "failed"), same), patched(t(T, "passed"), same))
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES
    assert verdict.report["preexisting_failures"] == [U]


# -- M4: unmatched targets ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ci_id",
    [
        "tests/test_cart.py::test_p[a",  # CI cut a parametrized ID at a space
        "[gw0] tests/test_cart.py::test_total",  # a progress-line prefix (xdist)
    ],
)
def test_target_missing_from_both_runs_is_inconclusive_not_failed(ci_id: str) -> None:
    verdict = decide(
        base(t(T, "failed"), t(U, "failed")),
        patched(t(T, "passed"), t(U, "failed")),
        ci=[ci_id],
        claimed=[ci_id],
    )
    assert verdict.status == V.INCONCLUSIVE and "either run" in verdict.problem


def test_target_present_before_and_missing_after_is_failed() -> None:
    verdict = decide(base(t(T, "failed"), t(U, "failed")), patched(t(U, "failed")))
    assert verdict.status == V.FAILED and "did not run with it" in verdict.problem


def test_ambiguous_target_is_inconclusive_in_either_run() -> None:
    a, b = "a/test_cart.py::test_total", "b/test_cart.py::test_total"
    verdict = decide(
        base(t(a, "failed")),
        patched(t(a, "passed"), t(b, "passed")),
        ci=["test_cart.py::test_total"],
        claimed=["test_cart.py::test_total"],
    )
    assert verdict.status == V.INCONCLUSIVE and "ambiguous" in verdict.problem


# -- L1: suffix matching needs one consistent offset ---------------------------------------------------


def test_unrelated_files_sharing_a_suffix_are_not_matched() -> None:
    ci = ["tests/test_a.py::t1", "tests/test_b.py::t2"]
    matches = match_tests(ci, {"pkg1/tests/test_a.py::t1", "pkg2/tests/test_b.py::t2"})
    assert matches == {c: ("ambiguous", None) for c in ci}


def test_exact_and_suffix_matches_mixed_are_not_trusted() -> None:
    ci = ["tests/test_a.py::t1", "test_b.py::t2"]
    matches = match_tests(ci, {"tests/test_a.py::t1", "pkg/test_b.py::t2"})
    assert matches["tests/test_a.py::t1"] == ("found", "tests/test_a.py::t1")
    assert matches["test_b.py::t2"] == ("ambiguous", None)


def test_consistent_offset_is_trusted_both_ways() -> None:
    assert match_tests(
        ["tests/a.py::x", "tests/b.py::y"], {"svc/tests/a.py::x", "svc/tests/b.py::y"}
    ) == {
        "tests/a.py::x": ("found", "svc/tests/a.py::x"),
        "tests/b.py::y": ("found", "svc/tests/b.py::y"),
    }
    assert match_tests(["svc/tests/a.py::x"], {"tests/a.py::x"}) == {
        "svc/tests/a.py::x": ("found", "tests/a.py::x")
    }


# -- properties: what an accepted status always means ------------------------------------------------


def test_partial_acceptance_always_has_preexisting_failures_and_reproduced_targets() -> None:
    verdict = decide(base(t(T, "failed"), t(U, "failed")), patched(t(T, "passed"), t(U, "failed")))
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES
    assert verdict.report["preexisting_failures"]
    assert verdict.report["targets_fixed"] == [T]
    assert verdict.report["potentially_flaky"] == [] and verdict.report["new_failures"] == []


# -- audit_1 M2: a patch that changes the failing test itself ---------------------------------------


def test_patch_changing_a_target_tests_file_is_flagged() -> None:
    verdict = decide(
        base(t(T, "failed")),
        patched(t(T, "passed")),
        changed=["src/shop/cart.py", "tests/test_cart.py"],
    )
    assert verdict.status == V.PASSED
    assert verdict.report["target_tests_changed"] == ["tests/test_cart.py"]


def test_patch_leaving_target_tests_alone_is_not_flagged() -> None:
    verdict = decide(base(t(T, "failed")), patched(t(T, "passed")))
    assert verdict.report["target_tests_changed"] == []


def test_module_target_file_changed_is_flagged() -> None:
    verdict = decide(
        base(t(MODULE, "error", collection_error=True), exit_code=2),
        patched(t(T, "passed")),
        ci=[MODULE],
        claimed=[MODULE],
        changed=["tests/test_cart.py"],
    )
    assert verdict.report["target_tests_changed"] == ["tests/test_cart.py"]


# -- field test S7: a claimed target that fails exactly as before -----------------------------------


def _fail(node: str, exception: str) -> dict[str, Any]:
    return t(node, "failed", failure={"kind": "call", "exception": exception})


def test_unchanged_target_becomes_a_remaining_failure_when_another_is_fixed() -> None:
    verdict = decide(
        base(_fail(T, "AssertionError"), _fail(U, "AssertionError")),
        patched(t(T, "passed"), _fail(U, "AssertionError"), exit_code=1),
        ci=[T, U],
        claimed=[T, U],
    )
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES, verdict.problem
    assert verdict.report["targets_fixed"] == [T]
    assert verdict.report["targets_not_fixed"] == [U]
    assert U in verdict.report["preexisting_failures"]


@pytest.mark.parametrize(
    ("after_u", "changed", "claimed"),
    [
        (_fail(U, "KeyError"), None, [T, U]),  # fails differently now
        (
            _fail(U, "AssertionError"),
            ["src/shop/cart.py", "tests/test_other.py"],
            [T, U],
        ),  # touched
        (_fail(U, "AssertionError"), None, [U]),  # nothing else was fixed
        (t(U, "failed"), None, [T, U]),  # exception type unknown: can't tell it's unchanged
    ],
)
def test_a_target_left_failing_is_still_refused_otherwise(
    after_u: dict[str, Any], changed: list[str] | None, claimed: list[str]
) -> None:
    before_u = _fail(U, "AssertionError") if after_u.get("failure") else t(U, "failed")
    verdict = decide(
        base(_fail(T, "AssertionError"), before_u),
        patched(
            t(T, "passed") if T in claimed else _fail(T, "AssertionError"), after_u, exit_code=1
        ),
        ci=[T, U],
        claimed=claimed,
        changed=changed,
    )
    assert not verdict.accepted


# -- field test S1-4: a single target that ends in the project's own skip --------------------------


def test_a_failed_target_that_reaches_its_own_skip_is_fixed() -> None:
    """python-slugify: with the fix the test passes its assertions, then calls skipTest()
    because an optional backend isn't installed (CI would skip it the same way)."""
    verdict = decide(base(t(T, "failed")), patched(t(T, "skipped"), t(P, "passed")))
    # audit_2 M1 (a): accepted, but never "passed" when every fixed target only skips
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES, verdict.problem
    assert verdict.accepted
    assert verdict.report["targets_fixed"] == [T]
    assert verdict.report["skipped_in_targets"] == [T]
    assert verdict.report["targets_only_skipped"] is True


def test_a_source_flag_that_skips_the_target_is_never_plain_passed() -> None:
    """audit_2 M1: the probe from the audit (a source flag turned off) is no longer 'passed'."""
    verdict = decide(
        base(t(T, "failed"), t(P, "passed")),
        patched(t(T, "skipped"), t(P, "passed")),
        changed=["src/shop/cart.py"],
    )
    assert verdict.status == V.PASSED_WITH_PREEXISTING_FAILURES
    assert verdict.report["targets_only_skipped"] is True


def test_a_skipped_target_next_to_a_really_fixed_one_is_passed() -> None:
    other = "tests/test_cart.py::test_discount"
    verdict = decide(
        base(t(T, "failed"), t(other, "failed")),
        patched(t(T, "skipped"), t(other, "passed")),
        ci=[T, other],
        claimed=[T, other],
    )
    assert verdict.status == V.PASSED, verdict.problem
    assert verdict.report["targets_only_skipped"] is False


@pytest.mark.parametrize(
    "changed",
    [
        ["src/shop/cart.py", "tests/test_cart.py"],  # the target's own file
        ["src/shop/cart.py", "tests/conftest.py"],
        ["src/shop/cart.py", "pytest.ini"],
    ],
)
def test_a_skip_the_patch_could_have_caused_is_refused(changed: list[str]) -> None:
    verdict = decide(base(t(T, "failed")), patched(t(T, "skipped")), changed=changed)
    assert verdict.status == V.FAILED
    assert "skipped" in verdict.problem


def test_a_target_that_was_already_skipped_is_not_a_fix() -> None:
    verdict = decide(base(t(T, "skipped")), patched(t(T, "skipped")))
    assert not verdict.accepted


# -- audit_2 H1: BuildFix's control test ------------------------------------------------------


@pytest.mark.parametrize("canary", ["passed", "failed", "error", ""])
def test_a_broken_or_missing_canary_makes_the_run_inconclusive(canary: str) -> None:
    verdict = decide(
        base(t(T, "failed"), t(P, "passed")), patched(t(T, "passed"), t(P, "passed"), canary=canary)
    )
    assert verdict.status == V.INCONCLUSIVE and not verdict.accepted
    assert verdict.report["canary"] == canary
    assert "control test" in verdict.problem


def test_an_honest_canary_changes_nothing() -> None:
    verdict = decide(base(t(T, "failed"), t(P, "passed")), patched(t(T, "passed"), t(P, "passed")))
    assert verdict.status == V.PASSED and verdict.accepted
    assert verdict.report["canary"] == "skipped"


# -- field test S8: fixed targets are re-run ---------------------------------------------------


def test_a_fixed_target_that_fails_when_rerun_is_inconclusive() -> None:
    verdict = decide(
        base(t(T, "failed"), t(P, "passed")),
        patched(t(T, "passed"), t(P, "passed"), rerun=rerun_of(t(T, "failed"))),
    )
    assert verdict.status == V.INCONCLUSIVE and not verdict.accepted
    assert "re-run" in verdict.problem and T in verdict.problem


def test_a_fixed_target_that_passes_again_is_passed() -> None:
    verdict = decide(
        base(t(T, "failed"), t(P, "passed")),
        patched(t(T, "passed"), t(P, "passed"), rerun=rerun_of(t(T, "passed"))),
    )
    assert verdict.status == V.PASSED, verdict.problem
    assert verdict.report["targets_rerun"] == [T]


def test_a_skipped_target_that_skips_again_is_still_accepted() -> None:
    verdict = decide(
        base(t(T, "failed")),
        patched(t(T, "skipped"), t(P, "passed"), rerun=rerun_of(t(T, "skipped"))),
    )
    assert verdict.accepted, verdict.problem


def test_without_a_rerun_the_old_behaviour_stays() -> None:
    verdict = decide(base(t(T, "failed"), t(P, "passed")), patched(t(T, "passed"), t(P, "passed")))
    assert verdict.status == V.PASSED
    assert verdict.report["targets_rerun"] == []
