"""Phase 4: a validated fix becomes a branch + PR through the Git Data API, exactly once."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings

from apps.agent_service.llm.fake import FakeLLMClient
from apps.agent_service.pull_requests import branch_name, build_body, neutralize_mentions
from apps.agent_service.sandbox_dispatch import InlineSandbox
from apps.github_integration.client import GitHubError
from apps.investigations.models import Investigation, ProposedFix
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
