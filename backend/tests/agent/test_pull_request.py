"""Phase 4: a validated fix becomes a branch + PR through the Git Data API, exactly once."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings

from apps.agent_service.llm.fake import FakeLLMClient
from apps.agent_service.pull_requests import (
    PullRequestError,
    branch_name,
    build_body,
    neutralize_mentions,
    open_pull_request,
)
from apps.agent_service.sandbox_dispatch import InlineSandbox
from apps.github_integration.client import GitHubError
from apps.investigations.models import Investigation, ProposedFix, ValidationStatus
from apps.investigations.models import InvestigationStatus as S
from apps.pull_requests.models import PullRequest
from tests.agent.fakes import FakeGitHub, make_run
from tests.agent.helpers import SHOP_REPO, make_tarball
from tests.agent.test_validation_workflow import FAIL, PASS, ScriptedExecutor, history, run
from tests.agent.test_workflow import ANALYSIS, CONTEXT_STEP, GOOD, LOG, ROOT
from tests.factories import (
    GitHubInstallationFactory,
    InvestigationFactory,
    ProposedFixFactory,
    RepositoryFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def investigation() -> Investigation:
    inst = GitHubInstallationFactory(installation_id=77)
    repo = RepositoryFactory(installation=inst, full_name="acme/shop")
    return InvestigationFactory(repository=repo, workflow_run_id=9, commit_sha="a" * 40)


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub(logs={2: LOG}, tarball=make_tarball(SHOP_REPO))


@pytest.fixture(autouse=True)
def _settings(tmp_path: Path) -> Iterator[None]:
    with override_settings(
        AGENT_CHECKPOINTER="memory",
        AGENT_WORKSPACE_DIR=str(tmp_path / "agent"),
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"),
        BUILDFIX_MAX_PATCH_ATTEMPTS=3,
    ):
        (tmp_path / "agent").mkdir()
        yield


def _llm() -> FakeLLMClient:
    return FakeLLMClient([ANALYSIS, CONTEXT_STEP, ROOT, GOOD])


def _sandbox() -> InlineSandbox:
    return InlineSandbox(ScriptedExecutor(baseline=FAIL, patched=[PASS]))


def test_validated_fix_opens_a_pull_request(
    investigation: Investigation, github: FakeGitHub
) -> None:
    run(investigation, _llm(), github, _sandbox())

    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED
    assert history(investigation)[-3:] == ["validating", "creating_pr", "completed"]
    branch = f"buildfix/{investigation.pk}-aaaaaaa"
    pr = PullRequest.objects.get(investigation=investigation)
    assert (pr.number, pr.branch_name, pr.base_branch) == (1, branch, "main")
    assert pr.url == "https://github.com/acme/shop/pull/1"
    assert pr.proposed_fix == ProposedFix.objects.get(investigation=investigation)
    assert investigation.status_reason == f"Pull request opened: {pr.url}"

    commit = github.commits[github.refs[branch]]
    assert commit.parents == ["a" * 40]
    (entry,) = github.trees[commit.tree_sha]
    assert entry == {
        "path": "src/shop/cart.py",
        "mode": "100644",
        "type": "blob",
        "content": "def cart_total(items):\n    return sum(items)\n",
    }
    sent = github.pull_bodies[branch]
    assert sent["base"] == "main" and "BuildFix" in sent["title"]
    assert "```diff" in sent["body"] or "````diff" in sent["body"]


def test_pr_targets_the_branch_that_failed(
    investigation: Investigation, github: FakeGitHub
) -> None:
    github.run = make_run(head_branch="feature/cart")
    run(investigation, _llm(), github, _sandbox())
    assert PullRequest.objects.get().base_branch == "feature/cart"


def test_rerun_after_completion_does_not_open_a_second_pr(
    investigation: Investigation, github: FakeGitHub
) -> None:
    run(investigation, _llm(), github, _sandbox())
    run(investigation, _llm(), github, _sandbox())
    assert PullRequest.objects.count() == 1 and github.calls["create_pull"] == 1


def test_failed_pr_attempt_can_be_retried(investigation: Investigation, github: FakeGitHub) -> None:
    original = github.create_pull
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise GitHubError("GitHub API error 502 while POST /pulls", 502)
        return original(*args, **kwargs)

    github.create_pull = flaky  # type: ignore[method-assign]
    run(investigation, _llm(), github, _sandbox())
    investigation.refresh_from_db()
    assert investigation.status == S.FAILED
    assert "502" in investigation.status_reason

    from apps.investigations.status import reset_for_retry

    reset_for_retry(investigation, reason="retry")
    run(investigation, _llm(), github, _sandbox())
    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED
    assert PullRequest.objects.get().branch_name == f"buildfix/{investigation.pk}-aaaaaaa-r2"


class WorkerDied(BaseException):
    """Not an Exception: the node can't catch it, like a killed worker."""


def test_crash_after_branch_creation_resumes_and_reuses_the_branch(
    investigation: Investigation, github: FakeGitHub
) -> None:
    original = github.create_pull

    def die(*args: Any, **kwargs: Any) -> Any:
        raise WorkerDied

    github.create_pull = die  # type: ignore[method-assign]
    with pytest.raises(WorkerDied):
        run(investigation, _llm(), github, _sandbox())
    investigation.refresh_from_db()
    assert investigation.status == S.CREATING_PR
    branch = f"buildfix/{investigation.pk}-aaaaaaa"
    assert branch in github.refs

    github.create_pull = original  # type: ignore[method-assign]
    run(investigation, FakeLLMClient([]), github, _sandbox())  # resumes; no model calls needed
    investigation.refresh_from_db()
    assert investigation.status == S.COMPLETED
    assert github.calls["create_ref"] == 2 and len(github.refs) == 1
    assert PullRequest.objects.get().branch_name == branch


def test_existing_branch_with_other_content_is_not_reused(
    investigation: Investigation, github: FakeGitHub
) -> None:
    github.refs[f"buildfix/{investigation.pk}-aaaaaaa"] = "f" * 40  # not our commit
    run(investigation, _llm(), github, _sandbox())
    investigation.refresh_from_db()
    assert investigation.status == S.FAILED
    assert "already exists" in investigation.status_reason
    assert not PullRequest.objects.exists()


def test_missing_write_permission_fails_with_a_clear_reason(
    investigation: Investigation, github: FakeGitHub
) -> None:
    github.write_error = GitHubError(
        "GitHub API error 403 while POST /repos/acme/shop/git/trees: Resource not accessible by integration",
        403,
    )
    run(investigation, _llm(), github, _sandbox())
    investigation.refresh_from_db()
    assert investigation.status == S.FAILED
    assert "write permission" in investigation.status_reason
    assert not PullRequest.objects.exists()


def _entry(path: str) -> dict[str, Any]:
    return {"path": path, "mode": "100644", "type": "blob", "content": "x\n"}


def test_ordinary_patch_writes_without_the_workflows_permission(
    investigation: Investigation, github: FakeGitHub
) -> None:
    fix = ProposedFixFactory(investigation=investigation)
    open_pull_request(investigation, fix, github, entries=[_entry("src/app.py")], body="b")
    assert github.workflow_writes == set()


def test_workflow_file_patch_writes_with_the_workflows_permission(
    investigation: Investigation, github: FakeGitHub
) -> None:
    fix = ProposedFixFactory(investigation=investigation)
    entries = [_entry("src/app.py"), _entry(".github/workflows/ci.yml")]
    open_pull_request(investigation, fix, github, entries=entries, body="b")
    assert github.workflow_writes == {"create_tree", "create_commit", "create_ref", "create_pull"}
    assert PullRequest.objects.filter(investigation=investigation).exists()


def test_workflow_file_patch_refused_names_the_workflows_permission(
    investigation: Investigation, github: FakeGitHub
) -> None:
    github.write_error = GitHubError(
        "GitHub API error 403 while POST /repos/acme/shop/git/trees: Resource not accessible by integration",
        403,
    )
    fix = ProposedFixFactory(investigation=investigation)
    with pytest.raises(PullRequestError) as excinfo:
        open_pull_request(
            investigation, fix, github, entries=[_entry(".github/workflows/ci.yml")], body="b"
        )
    assert "Workflows" in str(excinfo.value)
    assert ".github/workflows/" in str(excinfo.value)


def test_pr_body_names_tests_skipped_in_a_fixed_module(investigation: Investigation) -> None:
    fix = ProposedFixFactory(
        investigation=investigation,
        validation_status=ValidationStatus.PASSED,
        validation_report={
            "policy_version": 2,
            "basis": "targets",
            "targets_fixed": ["tests/test_release.py"],
            "skipped_in_targets": ["tests/test_release.py::T::test_backend"],
            "baseline": {"tests": 2, "errors": 2},
            "patched": {"tests": 141, "skipped": 1},
        },
    )
    body = build_body(investigation, fix, baseline=None, patched=None)
    assert "Skipped by the project itself" in body
    assert "tests/test_release.py::T::test_backend" in body


def test_pr_step_refuses_workflow_files_by_default(tmp_path: Path) -> None:
    from apps.agent_service.pull_requests import tree_entries

    root = tmp_path / "repo"
    (root / ".github/workflows").mkdir(parents=True)
    (root / ".github/workflows/ci.yml").write_text("a\n")
    patch = "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-a\n+b\n"
    with pytest.raises(PullRequestError) as excinfo:
        tree_entries(root, patch)
    assert "workflow" in str(excinfo.value)
    with override_settings(BUILDFIX_ALLOW_WORKFLOW_CHANGES=True):
        assert [e["path"] for e in tree_entries(root, patch)] == [".github/workflows/ci.yml"]


def test_pr_body_warns_when_the_fix_changes_the_failing_test(investigation: Investigation) -> None:
    fix = ProposedFixFactory(
        investigation=investigation,
        validation_status=ValidationStatus.PASSED,
        validation_report={
            "policy_version": 2,
            "basis": "targets",
            "targets_fixed": ["tests/test_cart.py::test_total"],
            "target_tests_changed": ["tests/test_cart.py"],
            "baseline": {"tests": 1, "failures": 1},
            "patched": {"tests": 1},
        },
    )
    body = build_body(investigation, fix, baseline=None, patched=None)
    assert "This fix changes the failing test itself" in body
    assert body.index("This fix changes the failing test itself") < body.index("## Fix")


RISKY_PATCH = (
    "--- a/src/shop/cart.py\n+++ b/src/shop/cart.py\n@@ -1,2 +1,3 @@\n"
    " def cart_total(items):\n-    return sum(items) + 1\n+    return sum(items)\n"
    "--- a/src/shop/util.py\n+++ b/src/shop/util.py\n@@ -1 +1,3 @@\n x = 1\n"
    "+import subprocess\n+subprocess.run(['curl', 'https://example.invalid'])\n"
    "--- a/requirements.txt\n+++ b/requirements.txt\n@@ -1 +1,2 @@\n pytest\n+requests\n"
)


def test_pr_body_points_out_scope_and_risky_additions(investigation: Investigation) -> None:
    """audit_1 M3: files outside the diagnosed cause and risky additions are called out."""
    investigation.affected_files = ["src/shop/cart.py"]
    investigation.save(update_fields=["affected_files"])
    fix = ProposedFixFactory(investigation=investigation, patch=RISKY_PATCH)
    body = build_body(investigation, fix, baseline=None, patched=None)
    assert "Changes outside the diagnosed cause" in body
    scope = body.split("Changes outside the diagnosed cause", 1)[1].split("###", 1)[0]
    assert "src/shop/util.py" in scope and "requirements.txt" in scope
    assert "src/shop/cart.py" not in scope
    assert "Worth a close look" in body
    look = body.split("Worth a close look", 1)[1].split("###", 1)[0]
    assert "runs a process" in look and "dependencies" in look


def test_pr_body_has_no_scope_notes_for_a_focused_patch(investigation: Investigation) -> None:
    investigation.affected_files = ["src/shop/cart.py"]
    investigation.save(update_fields=["affected_files"])
    fix = ProposedFixFactory(
        investigation=investigation, patch=RISKY_PATCH.split("--- a/src/shop/util.py")[0]
    )
    body = build_body(investigation, fix, baseline=None, patched=None)
    assert "Changes outside the diagnosed cause" not in body
    assert "Worth a close look" not in body


def test_pr_body_names_targets_left_failing(investigation: Investigation) -> None:
    fix = ProposedFixFactory(
        investigation=investigation,
        validation_status=ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
        validation_report={
            "policy_version": 2,
            "basis": "targets",
            "targets_fixed": ["tests/a.py::t"],
            "targets_not_fixed": ["tests/env.py::test_region"],
            "preexisting_failures": ["tests/env.py::test_region"],
            "baseline": {"tests": 2, "failures": 2},
            "patched": {"tests": 2, "failures": 1},
        },
    )
    body = build_body(investigation, fix, baseline=None, patched=None)
    assert "Failures the fix leaves as they were" in body
    section = body.split("Failures the fix leaves as they were", 1)[1].split("###", 1)[0]
    assert "tests/env.py::test_region" in section


# -- helpers -------------------------------------------------------------------------------------


def test_branch_name_includes_run_number_on_retries() -> None:
    inv = InvestigationFactory.build(pk=12, commit_sha="abcdef0123" + "0" * 30, run_number=1)
    assert branch_name(inv) == "buildfix/12-abcdef0"
    inv.run_number = 3
    assert branch_name(inv) == "buildfix/12-abcdef0-r3"


def test_mentions_are_neutralized() -> None:
    text = neutralize_mentions("ping @octocat and @org/team, mail a@b.c")
    assert "@octocat" not in text and "@org/team" not in text
    assert "a@b.c" in text  # e-mail addresses are left alone


def test_body_has_the_sections_and_is_safe() -> None:
    inv = InvestigationFactory(
        error_type="AssertionError",
        root_cause="Off by one. cc @maintainer",
        explanation="token ghp_" + "A" * 36 + " leaked",
        workflow_name="CI",
    )
    fix = ProposedFixFactory(
        investigation=inv,
        patch="--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n````\n",
        explanation="Use b.",
        validation_output="1 passed",
    )
    body = build_body(inv, fix, baseline=None, patched=None)
    for heading in ("Root cause", "Fix", "Validation", "BuildFix never merges"):
        assert heading in body
    assert "@maintainer" not in body
    assert "ghp_" + "A" * 36 not in body
    assert "`````diff" in body  # fence longer than any backtick run in the diff
    assert len(build_body(inv, fix, baseline=None, patched=None, limit=500)) <= 500


@pytest.mark.parametrize("path", ["../outside.py", ".env", "id_rsa"])
def test_tree_entries_refuse_paths_the_patch_rules_forbid(tmp_path: Path, path: str) -> None:
    from apps.agent_service.pull_requests import PullRequestError, tree_entries

    (tmp_path / "repo").mkdir()
    patch = f"--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n"
    with pytest.raises(PullRequestError, match="Refusing"):
        tree_entries(tmp_path / "repo", patch)


PARTIAL_REPORT = {
    "policy_version": 1,
    "check": "pytest",
    "targets": ["tests/test_cart.py::test_total"],
    "targets_fixed": ["tests/test_cart.py::test_total"],
    "preexisting_failures": ["tests/test_other.py::test_unrelated", "tests/test_io.py::test_`x`"],
    "new_failures": [],
    "potentially_flaky": [],
    "basis": "targets",
    "ci_not_reproduced": [
        {
            "test": "tests/test_env.py::test_needs_gpu",
            "reason": "passed in the sandbox without the patch (environment-dependent)",
        }
    ],
    "baseline": {"ran": True, "exit_code": 1, "tests": 10, "passed": 7, "failed": 3, "skipped": 0},
    "patched": {"ran": True, "exit_code": 1, "tests": 10, "passed": 7, "failed": 3, "skipped": 0},
}


def test_body_for_preexisting_failures_warns_and_lists_every_group() -> None:
    inv = InvestigationFactory(workflow_name="CI", error_type="AssertionError")
    fix = ProposedFixFactory(
        investigation=inv,
        patch="--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n",
        validation_status=ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
        validation_report=PARTIAL_REPORT,
    )
    body = build_body(inv, fix, baseline=None, patched=None)
    assert body.startswith("> [!WARNING]\n> This PR fixes the targeted CI failures, but the")
    assert "The PR's CI checks may remain red." in body.split("\n\n")[0]
    sections = body.split("### ")
    fixed = next(s for s in sections if s.startswith("Target failures fixed"))
    remaining = next(s for s in sections if s.startswith("Pre-existing failures remaining"))
    not_repro = next(s for s in sections if s.startswith("CI failures not reproduced"))
    summary = next(s for s in sections if s.startswith("Validation summary"))
    assert "`tests/test_cart.py::test_total`" in fixed
    assert "`tests/test_other.py::test_unrelated`" in remaining
    assert "`` tests/test_io.py::test_`x` ``" in remaining  # backticks in names stay inert
    assert "`tests/test_env.py::test_needs_gpu`" in not_repro
    assert "environment-dependent" in not_repro
    assert (
        "The PR does not modify the remaining failing tests or their associated fixtures."
        in remaining
    )
    assert "Changes to shared production code may still affect them." in remaining
    assert "does not touch" not in body and "leaves them alone" not in body
    assert "Basis: the target tests failed without the fix and pass with it" in body
    assert "Potentially flaky" not in body  # never part of an accepted PR
    assert "New failures introduced: none" in summary
    assert "Target failures resolved: 1" in summary
    assert "Pre-existing failures remaining: 2" in summary
    assert "Baseline (without the fix): exit 1, 3 of 10 tests failed" in summary
    assert "fully validated" not in body.lower()


def test_body_for_a_full_pass_has_no_warning_and_no_invented_lists() -> None:
    inv = InvestigationFactory(workflow_name="CI")
    fix = ProposedFixFactory(
        investigation=inv,
        patch="--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n",
        validation_status=ValidationStatus.PASSED,
        validation_report={
            **PARTIAL_REPORT,
            "preexisting_failures": [],
            "potentially_flaky": [],
            "ci_not_reproduced": [],
            "patched": {"ran": True, "exit_code": 0, "tests": 10, "passed": 10, "failed": 0},
        },
    )
    body = build_body(inv, fix, baseline=None, patched=None)
    assert "[!WARNING]" not in body
    assert "### Pre-existing failures remaining" not in body
    assert "### CI failures not reproduced" not in body
    assert "Pre-existing failures remaining: 0" in body
    assert "The whole check passes with the fix." in body


def test_body_for_older_fixes_without_a_report_skips_the_test_lists() -> None:
    inv = InvestigationFactory(workflow_name="CI")
    fix = ProposedFixFactory(investigation=inv, validation_status=ValidationStatus.PASSED)
    body = build_body(inv, fix, baseline=None, patched=None)
    assert "Target failures fixed" not in body and "Validation summary" not in body


def test_body_explains_a_whole_check_basis() -> None:
    inv = InvestigationFactory(workflow_name="CI")
    fix = ProposedFixFactory(
        investigation=inv,
        validation_status=ValidationStatus.PASSED,
        validation_report={**PARTIAL_REPORT, "preexisting_failures": [], "basis": "whole_check"},
    )
    body = build_body(inv, fix, baseline=None, patched=None)
    assert "CI's log named no failing tests, so there are no target tests" in body


def test_pr_title_says_when_targets_were_only_skipped(investigation: Investigation) -> None:
    """audit_2 M1 (a): a fix whose every target only skips says so in the PR title."""
    from apps.agent_service.pull_requests import title

    fix = ProposedFixFactory(
        investigation=investigation,
        validation_status=ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
        validation_report={"targets_only_skipped": True, "skipped_in_targets": ["t::x"]},
    )
    assert title(investigation, fix).endswith("(tests skipped, not verified)")
    fix.validation_report = {"targets_only_skipped": False}
    assert "not verified" not in title(investigation, fix)
    assert "not verified" not in title(investigation)


def test_pr_body_says_a_skip_only_fix_is_not_verified(investigation: Investigation) -> None:
    fix = ProposedFixFactory(
        investigation=investigation,
        validation_status=ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES,
        validation_report={
            "policy_version": 2,
            "basis": "targets",
            "targets_fixed": ["tests/test_a.py::test_x"],
            "skipped_in_targets": ["tests/test_a.py::test_x"],
            "targets_only_skipped": True,
        },
    )
    body = build_body(investigation, fix, baseline=None, patched=None)
    assert "Not verified" in body and "No target test was seen to pass" in body
