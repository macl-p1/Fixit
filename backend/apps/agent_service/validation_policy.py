"""Which sandbox results may become a pull request: the test-failure diff (SPEC §3.6).

Compares the baseline run (no patch) with the patched run test by test, using pytest node
IDs rebuilt from the JUnit report. Only evidence counts: exit codes and test counts alone never
accept a patch, and anything that can't be matched reliably is *inconclusive*, not a pass.

Accepted (a PR may be opened):

- ``passed``: the claimed target tests failed without the patch and pass with it, every test
  that ran without the patch still runs, and the whole collected suite passes. With no target
  tests at all, only when CI reported no failing tests either and the baseline shows a real
  failure (``basis = "whole_check"``, see SPEC §3.6).
- ``passed_with_preexisting_failures``: as above for the targets, but tests still fail; every
  one of them failed the same way without the patch (same test ID, outcome, failure kind and
  exception type), nothing new fails, and the patch doesn't touch their files or fixtures.

Not accepted (retried, never a PR):

- ``failed``: targets not fixed, tests that disappear, new or changed failures, a patch that
  touches a still-failing test, dependencies that don't install.
- ``inconclusive``: unusable reports (timeouts, collection errors, missing or broken JUnit),
  targets that weren't reproduced or can't be matched, new failures that pass when re-run on
  their own (flaky *or* an order-dependent regression: we can't tell, so no PR).

Target tests are the CI failing tests (from the job log) that the diagnosis claims to fix;
anything the model names that CI didn't report is ignored. File checks only cover the tests'
own files and fixtures: shared production code can still affect them indirectly.

Lint and type checks (ruff, flake8, mypy) have no per-test report and keep the exit-code rule.
"""

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from apps.investigations.models import ValidationStatus
from apps.sandbox_service.commands import is_pytest
from apps.sandbox_service.models import RunStatus, SandboxRun

BAD = ("failed", "error")
POLICY_VERSION = 2
ENV_DEPENDENT = "passed in the sandbox without the patch (environment-dependent)"
NOT_FOUND = "not found in the sandbox run"
AMBIGUOUS = "matches more than one sandbox test, or sandbox tests at inconsistent paths"
Match = tuple[str, str | None]  # ("found" | "absent" | "ambiguous", sandbox node ID)


@dataclass
class Verdict:
    status: ValidationStatus
    problem: str = ""
    report: dict[str, Any] = field(default_factory=dict)

    @property
    def accepted(self) -> bool:
        return self.status in (
            ValidationStatus.PASSED,
            ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
        )


# -- matching CI node IDs to sandbox node IDs ------------------------------------------------------


def _candidate(ci_id: str, sandbox_id: str) -> tuple[str, str] | None:
    """The path offset between a CI ID and a sandbox ID for the same test, if any."""
    if sandbox_id.endswith("/" + ci_id):
        return ("sandbox", sandbox_id[: -len(ci_id)])  # sandbox runs from a parent folder
    if ci_id.endswith("/" + sandbox_id):
        return ("ci", ci_id[: -len(sandbox_id)])  # CI ran from a parent folder
    return None


def match_tests(ci_ids: list[str], sandbox_ids: set[str]) -> dict[str, Match]:
    """Match CI node IDs to sandbox node IDs: exactly, or by a whole-path suffix when every
    suffix match uses the same folder offset. A suffix match is ambiguous when there's more
    than one candidate, when different CI tests need different offsets (or some match exactly
    and others only by suffix), or when the sandbox also has tests in the CI path's own top
    folder (so the CI path most likely means that folder, not a deeper copy)."""
    found: dict[str, Match] = {}
    offsets: dict[str, tuple[str, str]] = {}
    top_dirs = {s.split("/", 1)[0] for s in sandbox_ids if "/" in s.split("::", 1)[0]}
    for ci_id in ci_ids:
        if ci_id in sandbox_ids:
            found[ci_id] = ("found", ci_id)
            offsets[ci_id] = ("exact", "")
            continue
        candidates = [(s, off) for s in sandbox_ids if (off := _candidate(ci_id, s))]
        if len(candidates) != 1:
            found[ci_id] = ("ambiguous", None) if candidates else ("absent", None)
            continue
        sandbox_id, offset = candidates[0]
        ci_top = ci_id.split("::", 1)[0].split("/", 1)[0]
        if offset[0] == "sandbox" and "/" in ci_id.split("::", 1)[0] and ci_top in top_dirs:
            found[ci_id] = ("ambiguous", None)
            continue
        found[ci_id] = ("found", sandbox_id)
        offsets[ci_id] = offset
    if len(set(offsets.values())) > 1:  # inconsistent offsets: no suffix match is trusted
        for ci_id, offset in offsets.items():
            if offset[0] != "exact":
                found[ci_id] = ("ambiguous", None)
    return found


def resolve_test(ci_id: str, sandbox_ids: set[str]) -> Match:
    return match_tests([ci_id], sandbox_ids)[ci_id]


# -- reading runs ------------------------------------------------------------------------------


def _outcomes(run: SandboxRun | None) -> dict[str, str]:
    if run is None or run.test_results is None:
        return {}
    return {t["node_id"]: t["outcome"] for t in run.test_results if t.get("node_id")}


def fingerprints(run: SandboxRun) -> dict[str, tuple[str, str, str]]:
    """(outcome, failure kind, exception type) per failing test: how it fails, not why."""
    prints: dict[str, tuple[str, str, str]] = {}
    for t in run.test_results or []:
        if t.get("node_id") and t["outcome"] in BAD:
            failure = t.get("failure") or {}
            prints[t["node_id"]] = (
                t["outcome"],
                str(failure.get("kind", "")),
                str(failure.get("exception", "")),
            )
    return prints


def _counts(run: SandboxRun | None) -> dict[str, Any]:
    if run is None:
        return {"ran": False}
    summary: dict[str, Any] = {
        "ran": True,
        "exit_code": run.exit_code,
        "timed_out": run.timed_out,
        "report": run.report_status or "none",
    }
    if run.test_results is not None:
        outcomes = [t["outcome"] for t in run.test_results]
        summary |= {
            "tests": len(outcomes),
            "passed": outcomes.count("passed"),
            "failed": sum(o in BAD for o in outcomes),
            "skipped": outcomes.count("skipped"),
        }
    return summary


def _readable(run: SandboxRun | None) -> bool:
    """The run finished and has a per-test report we can read (collection errors allowed)."""
    return (
        run is not None
        and run.status == RunStatus.FINISHED
        and bool(run.install_ok)
        and not run.timed_out
        and run.report_status == "ok"
        and run.test_results is not None
    )


def _usable_report(run: SandboxRun) -> str | None:
    """Why a run's per-test results can't be fully trusted, or None if they can."""
    if not run.install_ok:
        return "dependencies could not be installed"
    if run.timed_out:
        return "the check timed out in the sandbox"
    if run.report_status != "ok" or run.test_results is None:
        return f"the JUnit test report was {run.report_status or 'missing'}"
    if any(t.get("collection_error") for t in run.test_results):
        return "pytest could not collect some tests (collection errors)"
    if run.exit_code not in (0, 1):
        return f"pytest did not complete normally (exit {run.exit_code})"
    if any(t["outcome"] in BAD and not t.get("node_id") for t in run.test_results):
        return "a failing test has no stable identity in the report"
    return None


# Files whose change could make a test skip without touching the test itself.
PYTEST_SETTINGS = frozenset({"pytest.ini", "tox.ini", "setup.cfg"})


def _module_state(after: dict[str, str], module: str) -> str:
    """A module target is fixed when it collects and its tests run: all pass ("passed"), or
    some pass and the rest skip ("passed_with_skips", accepted only if the patch can't have
    caused the skips: see ``_could_cause_skips``)."""
    if after.get(module) in BAD:
        return "still failing to collect"
    under = [o for node, o in after.items() if node.startswith(module + "::")]
    if not under:
        return "absent"
    if any(o in BAD for o in under):
        return "failing"
    if all(o == "passed" for o in under):
        return "passed"
    return "passed_with_skips" if "passed" in under else "skipped"


def _could_cause_skips(changed_files: list[str], module: str) -> str | None:
    """A changed file that could make tests in ``module`` skip: the module itself, a conftest.py
    above it, fixtures above it, or pytest settings. (Added skip markers, pytest hooks and
    test-selection settings are already refused by the patch rules.)"""
    for path in changed_files:
        if path in PYTEST_SETTINGS or _protected(path, {module}):
            return path
    return None


def _disappeared(baseline: SandboxRun, after: dict[str, str]) -> list[str]:
    """Tests that ran without the patch but not with it. A module that failed to collect
    before counts as present once its tests run (or it still errors)."""
    gone: list[str] = []
    for t in baseline.test_results or []:
        node = t.get("node_id")
        if not node:
            continue
        if t.get("collection_error"):
            if node in after or any(k.startswith(node + "::") for k in after):
                continue
            gone.append(node)
        elif node not in after:
            gone.append(node)
    return gone


def _protected(path: str, test_files: set[str]) -> str | None:
    """The remaining failing test ``path`` belongs to, if the patch may not change it: the
    test's own file, a conftest.py above it, or anything under a fixtures/ folder above it."""
    pure = PurePosixPath(path)
    for test_file in sorted(test_files):
        if path == test_file:
            return test_file
        ancestors = [*PurePosixPath(test_file).parents]  # ..., "tests", "."
        parent = pure.parent
        if pure.name == "conftest.py" and parent in ancestors:
            return test_file
        if any(parent == a / "fixtures" or a / "fixtures" in parent.parents for a in ancestors):
            return test_file
    return None


def _unchanged_failure(
    baseline: SandboxRun | None, patched: SandboxRun, node: str, changed_files: list[str]
) -> bool:
    """A claimed target that fails exactly as before (outcome, failure kind, known exception
    type), and whose test file, conftest or fixtures the patch doesn't touch: it can stay as a
    remaining failure if another target is fixed (field test S7). The remaining-failure
    checks below still apply to it."""
    if baseline is None:
        return False
    before = fingerprints(baseline).get(node)
    after = fingerprints(patched).get(node)
    if before is None or before != after or after[2] in ("", "unknown"):
        return False
    test_file = node.split("::", 1)[0]
    return not any(_protected(path, {test_file}) for path in changed_files)


_DELETED_OR_RENAMED = re.compile(
    r"^(?:\+\+\+ /dev/null|deleted file mode |rename (?:from|to) )", re.M
)


def _deletes_or_renames(patch: str) -> bool:
    """Whether a unified diff deletes or renames any file (safer S1-4 skip rule: removing a
    module can make a test skip itself through importorskip without touching the test)."""
    if _DELETED_OR_RENAMED.search(patch):
        return True
    old = re.findall(r"^--- (?:a/)?(\S+)", patch, re.M)
    new = re.findall(r"^\+\+\+ (?:b/)?(\S+)", patch, re.M)
    return any(
        o != "/dev/null" and n != "/dev/null" and o != n for o, n in zip(old, new, strict=False)
    )


def _names(items: list[str]) -> str:
    return ", ".join(items[:5]) + (f" and {len(items) - 5} more" if len(items) > 5 else "")


# -- the decision --------------------------------------------------------------------------------


def evaluate(
    *,
    baseline: SandboxRun | None,
    patched: SandboxRun,
    ci_failures: list[str],
    claimed: list[str],
    changed_files: list[str],
    patch: str = "",
) -> Verdict:
    ci = list(dict.fromkeys(c.strip() for c in ci_failures if c.strip()))
    claimed_set = {c.strip() for c in claimed}
    targets = [c for c in ci if c in claimed_set]
    report: dict[str, Any] = {
        "policy_version": POLICY_VERSION,
        "check": "pytest" if is_pytest(list(patched.check_command)) else "other",
        "basis": "",
        "targets": targets,
        "targets_fixed": [],
        "preexisting_failures": [],
        "new_failures": [],
        "changed_failures": [],
        "disappeared": [],
        "potentially_flaky": [],
        "ci_not_reproduced": [],
        "baseline": _counts(baseline),
        "patched": _counts(patched),
        # audit_1 M2: the patch edits a file of a test it claims to fix. Reported, not refused:
        # sometimes the test really is wrong, but a reviewer must know.
        "target_tests_changed": sorted(
            {target.split("::", 1)[0] for target in targets} & set(changed_files)
        ),
    }

    def verdict(status: ValidationStatus, problem: str = "") -> Verdict:
        if status == ValidationStatus.INCONCLUSIVE:
            report["inconclusive_reason"] = problem
        return Verdict(status, problem, report)

    if not patched.install_ok:
        return verdict(
            ValidationStatus.FAILED, "dependencies could not be installed with the patch applied"
        )
    if report["check"] == "other":
        if patched.exit_code == 0 and not patched.timed_out:
            report["basis"] = "exit_code"
            return verdict(ValidationStatus.PASSED)
        if patched.timed_out:
            return verdict(ValidationStatus.FAILED, "the check timed out in the sandbox")
        return verdict(
            ValidationStatus.FAILED,
            f"the check still fails in the sandbox (exit {patched.exit_code})",
        )

    # What the baseline shows. A timed-out run, a missing or broken report, or a run from before
    # per-test results existed (report_status "") is never evidence for anything.
    base_ok = _readable(baseline)
    before = _outcomes(baseline) if base_ok else {}
    base_matches = match_tests(ci, set(before)) if base_ok else {}
    for ci_id, (state, sandbox_id) in base_matches.items():
        if state == "absent":
            report["ci_not_reproduced"].append({"test": ci_id, "reason": NOT_FOUND})
        elif state == "ambiguous":
            report["ci_not_reproduced"].append({"test": ci_id, "reason": AMBIGUOUS})
        elif sandbox_id and before[sandbox_id] not in BAD:
            report["ci_not_reproduced"].append({"test": ci_id, "reason": ENV_DEPENDENT})

    # The patched run must be complete and reliable before anything is read from it.
    problem = _usable_report(patched)
    if problem:
        return verdict(ValidationStatus.INCONCLUSIVE, problem)
    # audit_2 H1: BuildFix's control test must have run and come out xfailed. Anything else means
    # the repository, with the patch, changed how pytest runs or reports tests.
    report["canary"] = patched.canary
    if patched.canary != "skipped":
        found = f"came out {patched.canary}" if patched.canary else "is missing"
        return verdict(
            ValidationStatus.INCONCLUSIVE,
            f"BuildFix's control test {found} in the run with the patch, so this run's results "
            "can't be trusted (the code may change how pytest runs or reports tests)",
        )
    after = _outcomes(patched)
    results = patched.test_results or []  # not None: checked above
    after_matches = match_tests(ci, set(after))

    # Every target: failed without the patch (reproduced), and passes with it.
    if targets and not base_ok:
        return verdict(
            ValidationStatus.INCONCLUSIVE,
            "the baseline (without the patch) has no usable test report, so the target tests "
            "can't be confirmed as failing before the patch",
        )
    fixed: list[str] = []
    unfixed: list[str] = []
    skip_fixed: list[str] = []  # targets that went from failing to the project's own skip
    for target in targets:
        b_state, b_id = base_matches[target]
        a_state, a_id = after_matches[target]
        if "ambiguous" in (b_state, a_state):
            return verdict(
                ValidationStatus.INCONCLUSIVE, f"target test {target} is ambiguous: {AMBIGUOUS}"
            )
        if b_state == "absent" or b_id is None:
            where = "either run" if a_state == "absent" else "the baseline (without the patch)"
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                f"target test {target} could not be matched in {where}, so it was not reproduced",
            )
        if before[b_id] not in BAD:
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                f"target test {target} was not reproduced: it {before[b_id]} in the baseline "
                "(without the patch)",
            )
        if "::" not in b_id:  # a module that failed to collect in CI and in the baseline
            state = _module_state(after, b_id)
            if state == "passed_with_skips":
                culprit = _could_cause_skips(changed_files, b_id)
                if culprit:
                    return verdict(
                        ValidationStatus.FAILED,
                        f"target module {target} has skipped tests with the patch, and the "
                        f"patch changes {culprit}, which could cause them",
                    )
                skipped_here = sorted(
                    n for n, o in after.items() if n.startswith(b_id + "::") and o == "skipped"
                )
                report.setdefault("skipped_in_targets", []).extend(skipped_here)
            elif state != "passed":
                return verdict(
                    ValidationStatus.FAILED, f"target module {target} is {state} with the patch"
                )
            fixed.append(b_id)
            continue
        if a_state == "absent" or a_id is None:
            return verdict(
                ValidationStatus.FAILED,
                f"target test {target} ran without the patch but did not run with it",
            )
        if a_id != b_id:
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                f"target test {target} matched different tests in the two runs",
            )
        if after[a_id] == "skipped" and before[b_id] in BAD:
            # Field test S1-4: the fix gets the test past its failing assertions to the
            # project's own skip (an optional backend absent). Accepted only if the patch
            # can't have caused the skip; patch rules already refuse added skip markers.
            culprit = _could_cause_skips(changed_files, a_id.split("::", 1)[0])
            if not culprit and _deletes_or_renames(patch):
                return verdict(
                    ValidationStatus.FAILED,
                    f"target test {target} is skipped with the patch, and the patch deletes or "
                    "renames files, which could make a test skip itself",
                )
            if culprit:
                return verdict(
                    ValidationStatus.FAILED,
                    f"target test {target} is skipped with the patch, and the patch changes "
                    f"{culprit}, which could cause it",
                )
            report.setdefault("skipped_in_targets", []).append(a_id)
            skip_fixed.append(a_id)
            fixed.append(a_id)
            continue
        if after[a_id] != "passed":
            if _unchanged_failure(baseline, patched, a_id, changed_files):
                unfixed.append(a_id)  # field test S7: likely needs an environment change
                continue
            return verdict(
                ValidationStatus.FAILED,
                f"target test {target} is still {after[a_id]} with the patch",
            )
        fixed.append(a_id)
    if unfixed and not fixed:
        return verdict(
            ValidationStatus.FAILED,
            f"target test {_names(unfixed)} is still failing with the patch, and no target "
            "was fixed",
        )
    report["targets_fixed"] = fixed
    report["targets_not_fixed"] = unfixed
    # audit_2 M1 (a, owner's choice): in the same sandbox, a target that failed and now skips was
    # made to skip by the patch. Accepted, but never "passed" unless some target really passes.
    report["targets_only_skipped"] = bool(fixed) and len(skip_fixed) == len(fixed)
    # Field test S8: a fixed target the sandbox re-ran on its own must come out the same again
    # (passed, or skipped for a skip-fixed one); otherwise it may have passed by luck.
    rerun = patched.rerun_results or {}
    rerun_ids = set(rerun.get("tests") or [])
    report["targets_rerun"] = [a for a in fixed if a in rerun_ids]
    if report["targets_rerun"] and rerun.get("status") == "ok" and rerun.get("results") is not None:
        again = {r["node_id"]: r["outcome"] for r in rerun["results"] if r.get("node_id")}
        flaky = [
            a
            for a in report["targets_rerun"]
            if again.get(a) != ("skipped" if a in skip_fixed else "passed")
        ]
        if flaky:
            report["potentially_flaky"] = flaky
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                f"target tests passed with the patch but not when re-run on their own "
                f"({_names(flaky)}): they may be flaky, so the fix can't be confirmed",
            )

    # No test that ran without the patch may stop running with it (identities first, then a
    # count check for tests that have no identity).
    if base_ok and baseline is not None:
        gone = _disappeared(baseline, after)
        if gone:
            report["disappeared"] = gone
            return verdict(
                ValidationStatus.FAILED,
                f"tests that ran without the patch no longer run with it: {_names(gone)}",
            )
        before_count = sum(1 for t in baseline.test_results or [] if not t.get("collection_error"))
        if len(results) < before_count:
            return verdict(
                ValidationStatus.FAILED,
                f"fewer tests ran with the patch ({len(results)}) than without it ({before_count})",
            )

    failing_after = [t["node_id"] for t in results if t["outcome"] in BAD]
    if patched.exit_code == 0 and not failing_after:
        if targets:
            report["basis"] = "targets"
            if report["targets_only_skipped"]:
                return verdict(ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES)
            return verdict(ValidationStatus.PASSED)
        if ci:
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                "CI reported failing tests but the diagnosis claimed none of them, so there is "
                "no target to confirm",
            )
        if not base_ok or not any(o in BAD for o in before.values()):
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                "no target tests, and the baseline doesn't show a reproducible test failure",
            )
        report["basis"] = "whole_check"  # SPEC §3.6: no CI test IDs; whole check failed → passes
        return verdict(ValidationStatus.PASSED)

    # Tests still fail: only acceptable if each one failed the same way before the patch.
    base_problem = _usable_report(baseline) if baseline is not None else "it did not run"
    if base_problem or not base_ok or baseline is None:
        return verdict(
            ValidationStatus.INCONCLUSIVE,
            f"tests still fail and the baseline can't tell pre-existing failures from new ones "
            f"({base_problem or 'no usable report'})",
        )
    if not targets:
        return verdict(
            ValidationStatus.INCONCLUSIVE,
            "tests still fail and no target tests are known (the diagnosis claimed none of "
            "CI's failing tests), so the remaining failures can't be attributed",
        )

    before_bad = {n for n, o in before.items() if o in BAD}
    new = [n for n in failing_after if n not in before_bad]
    if new:
        rerun = patched.rerun_results or {}
        if rerun.get("status") in (None, "skipped") or set(new) - set(rerun.get("tests", [])):
            report["new_failures"] = new
            return verdict(
                ValidationStatus.FAILED,
                f"the patch makes tests fail that passed before: {_names(new)}",
            )
        if rerun.get("status") != "ok" or rerun.get("results") is None:
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                f"the isolated re-run of new failures was unreliable "
                f"(report {rerun.get('status')})",
            )
        again = {r["node_id"]: r["outcome"] for r in rerun["results"] if r.get("node_id")}
        confirmed = [n for n in new if again.get(n) in BAD]
        if confirmed:
            report["new_failures"] = confirmed
            return verdict(
                ValidationStatus.FAILED,
                f"the patch makes tests fail that passed before: {_names(confirmed)}",
            )
        unclear = [n for n in new if again.get(n) != "passed"]
        if unclear:
            return verdict(
                ValidationStatus.INCONCLUSIVE,
                f"new failures could not be re-run reliably: {_names(unclear)}",
            )
        report["potentially_flaky"] = new
        return verdict(
            ValidationStatus.INCONCLUSIVE,
            f"tests that passed before the patch fail with it but pass when re-run on their own "
            f"({_names(new)}): a flaky test or an order-dependent regression caused by the "
            "patch; no pull request is opened",
        )

    before_prints = fingerprints(baseline)
    after_prints = fingerprints(patched)
    changed = [n for n in failing_after if before_prints.get(n) != after_prints.get(n)]
    if changed:
        report["changed_failures"] = [
            {"test": n, "before": list(before_prints[n]), "after": list(after_prints[n])}
            for n in changed
        ]
        return verdict(
            ValidationStatus.FAILED,
            f"tests that already failed now fail differently with the patch: {_names(changed)}",
        )
    report["preexisting_failures"] = failing_after

    # The patch must leave the still-failing tests' files and fixtures alone.
    remaining_files = {n.split("::", 1)[0] for n in failing_after}
    for path in changed_files:
        owner = _protected(path, remaining_files)
        if owner:
            return verdict(
                ValidationStatus.FAILED,
                f"the patch modifies {path}, which belongs to {owner}, a test file that still "
                "fails",
            )
    report["basis"] = "targets"
    return verdict(ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES)
