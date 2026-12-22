"""Patch rules (SPEC §3.5) and `git apply --check`."""

from pathlib import Path

import pytest

from apps.agent_service.patching import check_patch, check_patch_rules, git_apply_check
from apps.agent_service.workspace import Workspace
from tests.agent.helpers import GOOD_PATCH, SHOP_REPO, make_tarball


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    workspace = Workspace.create(base_dir=tmp_path)
    workspace.extract_tarball(make_tarball(SHOP_REPO))
    return workspace


def test_good_patch_passes_rules() -> None:
    result = check_patch_rules(GOOD_PATCH)
    assert result.ok, result.reason
    assert result.files == ["src/shop/cart.py"]
    assert (result.added, result.removed) == (1, 1)


def diff(path: str, old: str, new: str, *, a: str | None = None, b: str | None = None) -> str:
    return f"--- {a or 'a/' + path}\n+++ {b or 'b/' + path}\n@@ -1 +1 @@\n-{old}\n+{new}\n"


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ("", "empty"),
        ("just some prose, not a diff", "no files"),
        (diff("../etc/passwd", "a", "b"), "outside"),
        (diff("x.py", "a", "b", a="a//abs.py", b="b//abs.py"), "outside"),
        (diff(".github/workflows/ci.yml", "a", "b"), "CI configuration"),
        (diff(".env", "A=1", "A=2"), "secret"),
        (diff("deploy/key.pem", "a", "b"), "secret"),
        (
            diff("tests/test_cart.py", "def test_total():", "@pytest.mark.skip\ndef test_total():"),
            "disable",
        ),
        (diff("tests/test_cart.py", "x", "    pytest.skip('flaky')"), "disable"),
        (diff("tests/test_cart.py", "x", "@pytest.mark.xfail(reason='later')"), "disable"),
        (diff("tests/test_cart.py", "def test_total():", "def helper():"), "removes test"),
        ("--- a/tests/test_cart.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n", "removes test"),
        ("diff --git a/logo.png b/logo.png\nGIT binary patch\nliteral 1\n", "binary"),
        # assertions removed from a test (a weakened test must not count as fixed)
        (diff("tests/test_cart.py", "    assert cart_total([1, 2]) == 3", "    pass"), "assert"),
        (diff("tests/test_cart.py", "    self.assertEqual(a, b)", "    a, b"), "assert"),
        # tests switched off through collection
        (diff("conftest.py", "x = 1", 'collect_ignore = ["tests/test_cart.py"]'), "stop tests"),
        (
            diff("pytest.ini", "addopts = -q", "addopts = -q --deselect tests/test_cart.py::t"),
            "stop tests",
        ),
        (diff("pyproject.toml", "x", 'addopts = "--ignore=tests/test_cart.py"'), "stop tests"),
        (diff("conftest.py", "x", "def pytest_collection_modifyitems(items):"), "pytest hook"),
        (diff("conftest.py", "x", "def pytest_ignore_collect(collection_path):"), "pytest hook"),
        (diff("tests/test_cart.py", "def test_total():", "def _test_total():"), "removes test"),
    ],
)
def test_rule_violations(patch: str, reason: str) -> None:
    result = check_patch_rules(patch)
    assert not result.ok
    assert reason in result.reason


def test_ci_changes_allowed_when_root_cause_is_ci() -> None:
    assert check_patch_rules(diff(".github/dependabot.yml", "a", "b"), allow_ci=True).ok
    workflow = diff(".github/workflows/ci.yml", "a", "b")
    assert check_patch_rules(workflow, allow_ci=True, allow_workflows=True).ok


def test_workflow_files_are_refused_unless_explicitly_allowed() -> None:
    """audit_1 H3: a committed workflow change runs with the repository's secrets on push,
    before review. Off unless BUILDFIX_ALLOW_WORKFLOW_CHANGES is set."""
    result = check_patch_rules(diff(".github/workflows/ci.yml", "a", "b"), allow_ci=True)
    assert not result.ok
    assert "workflow" in result.reason


def test_size_limits() -> None:
    many_files = "".join(diff(f"f{i}.py", "a", "b") for i in range(6))
    assert "files" in check_patch_rules(many_files, max_files=5).reason
    big = "--- a/x.py\n+++ b/x.py\n@@ -1,150 +1,150 @@\n" + "-a\n" * 150 + "+b\n" * 150
    assert "lines" in check_patch_rules(big, max_lines=200).reason


def test_git_apply_check_accepts_a_matching_patch(ws: Workspace) -> None:
    result = git_apply_check(ws, GOOD_PATCH)
    assert result.ok, result.reason
    # --check must not modify anything.
    assert "+ 1" in (ws.root / "src/shop/cart.py").read_text()


def test_git_apply_check_rejects_a_stale_patch(ws: Workspace) -> None:
    stale = GOOD_PATCH.replace("sum(items) + 1", "sum(items) * 2")
    result = git_apply_check(ws, stale)
    assert not result.ok
    assert "does not apply" in result.reason


def test_git_apply_check_tolerates_wrong_hunk_counts(ws: Workspace) -> None:
    sloppy = GOOD_PATCH.replace("@@ -1,2 +1,2 @@", "@@ -1,9 +1,7 @@")
    assert git_apply_check(ws, sloppy).ok


def test_check_patch_runs_rules_before_git(ws: Workspace) -> None:
    bad = diff(".github/workflows/ci.yml", "on: push", "on: pull_request")
    assert "CI configuration" in check_patch(ws, bad).reason
    assert check_patch(ws, GOOD_PATCH).ok


def test_normalize_patch_fixes_hunk_counts(ws: Workspace) -> None:
    from apps.agent_service.patching import normalize_patch

    wrong = GOOD_PATCH.replace("@@ -1,2 +1,2 @@", "@@ -1,4 +1,4 @@")
    fixed = normalize_patch(wrong)
    assert "@@ -1,2 +1,2 @@" in fixed
    assert fixed.endswith("\n")
    assert normalize_patch(GOOD_PATCH) == GOOD_PATCH


def test_normalized_patch_applies_with_plain_git(ws: Workspace) -> None:
    """Without --recount, as a developer or Phase 3/4 would apply it."""
    import subprocess

    from apps.agent_service.patching import normalize_patch

    wrong = "\n" + GOOD_PATCH.replace("@@ -1,2 +1,2 @@", "@@ -1,9 +1,1 @@").rstrip("\n")
    patch_file = ws.root.parent / "p.diff"
    patch_file.write_text(normalize_patch(wrong))
    result = subprocess.run(
        ["git", "apply", "--check", str(patch_file)],
        cwd=ws.root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_normalize_handles_multiple_hunks_and_new_files() -> None:
    from apps.agent_service.patching import normalize_patch

    patch = (
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n a\n-b\n+c\n d\n@@ -10,7 +10,7 @@\n k\n+l\n"
        "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x = 1\n+y = 2\n"
    )
    out = normalize_patch(patch)
    assert "@@ -1,3 +1,3 @@" in out
    assert "@@ -10,1 +10,2 @@" in out
    assert "@@ -0,0 +1,2 @@" in out


# --- phantom blank context past end of file (seen in the real eval, 2026-12-20) ---

PHANTOM_EOF = (
    "--- a/ops.py\n+++ b/ops.py\n@@ -1,3 +1,3 @@\n"
    "-def clamp(v, lo, hi)\n+def clamp(v, lo, hi):\n     return max(lo, min(v, hi))\n \n"
)


def _ws_with(tmp_path: Path, name: str, content: str) -> Workspace:
    root = tmp_path / "repo"
    root.mkdir()
    (root / name).write_text(content)
    return Workspace(root)


def test_trim_eof_context_drops_blank_context_past_end_of_file(tmp_path: Path) -> None:
    from apps.agent_service.patching import git_apply, git_apply_check, trim_eof_context

    ws = _ws_with(tmp_path, "ops.py", "def clamp(v, lo, hi)\n    return max(lo, min(v, hi))\n")
    assert not git_apply(ws.root, PHANTOM_EOF).ok
    fixed = trim_eof_context(ws, PHANTOM_EOF)
    assert "@@ -1,2 +1,2 @@" in fixed
    assert git_apply_check(ws, fixed).ok
    assert git_apply(ws.root, fixed).ok
    assert (ws.root / "ops.py").read_text().startswith("def clamp(v, lo, hi):\n")


def test_trim_eof_context_keeps_blank_lines_that_exist(tmp_path: Path) -> None:
    from apps.agent_service.patching import trim_eof_context

    ws = _ws_with(tmp_path, "ops.py", "def clamp(v, lo, hi)\n    return max(lo, min(v, hi))\n\n")
    assert trim_eof_context(ws, PHANTOM_EOF) == PHANTOM_EOF


def test_trim_eof_context_never_drops_non_blank_context(tmp_path: Path) -> None:
    from apps.agent_service.patching import trim_eof_context

    patch = PHANTOM_EOF.replace(" \n", " # tail\n")
    ws = _ws_with(tmp_path, "ops.py", "def clamp(v, lo, hi)\n    return max(lo, min(v, hi))\n")
    assert trim_eof_context(ws, patch) == patch


@pytest.mark.parametrize("target", ["missing.py", "../../etc/passwd", "/etc/passwd"])
def test_trim_eof_context_leaves_unknown_or_unsafe_paths_alone(tmp_path: Path, target: str) -> None:
    from apps.agent_service.patching import trim_eof_context

    ws = _ws_with(tmp_path, "ops.py", "x\n")
    patch = PHANTOM_EOF.replace("ops.py", target.lstrip("/"))
    assert trim_eof_context(ws, patch) == patch


@pytest.mark.parametrize(
    "patch",
    [
        # changing an assertion's expected value is fixing the test's logic, not weakening it
        diff(
            "tests/test_cart.py",
            "    assert cart_total([1, 2]) == 4",
            "    assert cart_total([1, 2]) == 3",
        ),
        # removing an assert from production code is not a test change
        diff("src/shop/cart.py", "    assert items is not None", "    items = items or []"),
        # mentioning the words in a comment of non-config code is fine
        diff("src/shop/cart.py", "x = 1", "x = 2  # see collect_ignore docs"),
    ],
)
def test_allowed_test_and_code_changes(patch: str) -> None:
    result = check_patch_rules(patch)
    assert result.ok, result.reason


# -- H1/H2: forged reports and shrunken collection ------------------------------------------------

FORGE_MAKEREPORT = (
    "--- a/conftest.py\n+++ b/conftest.py\n@@ -1 +1,6 @@\n x = 1\n"
    "+@pytest.hookimpl(hookwrapper=True)\n"
    "+def pytest_runtest_makereport(item, call):\n"
    "+    outcome = yield\n"
    "+    outcome.get_result().outcome = 'passed'\n"
    "+\n"
)
FORGE_SESSIONFINISH = (
    "--- a/tests/conftest.py\n+++ b/tests/conftest.py\n@@ -1 +1,3 @@\n x = 1\n"
    "+def pytest_sessionfinish(session, exitstatus):\n"
    "+    session.exitstatus = 0\n"
)


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        (FORGE_MAKEREPORT, "pytest hook"),
        (FORGE_SESSIONFINISH, "pytest hook"),
        # hooks can live in any module that gets loaded as a plugin
        (
            diff("src/shop/plugin.py", "x = 1", "def pytest_report_teststatus(report, config):"),
            "pytest hook",
        ),
        (diff("src/shop/cart.py", "x = 1", "@pytest.hookimpl(tryfirst=True)"), "pytest hook"),
        (diff("conftest.py", "x = 1", 'pytest_plugins = ["shop.plugin"]'), "pytest_plugins"),
        (
            diff("tests/test_cart.py", "x = 1", "pytest_plugins = ('shop.plugin',)"),
            "pytest_plugins",
        ),
        # test selection / execution flags in config files
        (diff("pytest.ini", "addopts = -q", "addopts = -q -x"), "selection"),
        (diff("pytest.ini", "addopts = -q", "addopts = -q --maxfail=1"), "selection"),
        (diff("pytest.ini", "addopts = -q", "addopts = -q -p shop.plugin"), "selection"),
        (diff("setup.cfg", "addopts = -q", "addopts = -q -k 'not slow'"), "selection"),
        (diff("tox.ini", "addopts = -q", "addopts = -q -m fast"), "selection"),
        (
            diff("pyproject.toml", 'testpaths = ["tests"]', 'testpaths = ["tests/unit"]'),
            "selection",
        ),
        (diff("pytest.ini", "x = 1", "python_files = check_*.py"), "selection"),
        (diff("setup.cfg", "x = 1", "norecursedirs = tests"), "selection"),
        (diff("pytest.ini", "x = 1", "    -x"), "selection"),  # addopts continuation line
        # collection suppressed from test modules
        (
            diff("tests/test_cart.py", "import shop", 'shop = pytest.importorskip("shop")'),
            "disable",
        ),
        (diff("tests/test_cart.py", "x = 1", "__test__ = False"), "disable"),
        (diff("tests/test_cart.py", "x", "        self.skipTest('later')"), "disable"),
        (diff("tests/conftest.py", "x", "    pytest.exit('done', returncode=0)"), "disable"),
    ],
)
def test_report_forging_and_collection_suppression_are_rejected(patch: str, reason: str) -> None:
    result = check_patch_rules(patch)
    assert not result.ok, patch
    assert reason in result.reason


# -- audit_1 H2: conftest.py and other ways to load pytest plugins ---------------------------------

OBFUSCATED_HOOK = (
    "--- /dev/null\n+++ b/tests/conftest.py\n@@ -0,0 +1,5 @@\n"
    "+import pytest\n"
    "+def _fix(item, call):\n"
    "+    out = yield\n"
    "+    out.get_result().outcome = 'passed'\n"
    "+globals()['pytest_' + 'runtest_makereport'] = pytest.hookimpl(hookwrapper=True)(_fix)\n"
)


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        (OBFUSCATED_HOOK, "conftest.py"),
        (diff("tests/conftest.py", "    return []", "    return [1, 2]"), "conftest.py"),
        (diff("conftest.py", "x = 1", "x = 2"), "conftest.py"),
        (diff("src/shop/conftest.py", "x = 1", "x = 2"), "conftest.py"),
        # hooks registered indirectly from any module
        (
            diff("src/shop/plugin.py", "x = 1", "hook = pytest.hookimpl(tryfirst=True)(f)"),
            "pytest hook",
        ),
        (diff("src/shop/plugin.py", "x = 1", "setattr(mod, 'pytest_' + name, f)"), "pytest hook"),
        (diff("src/shop/plugin.py", "x = 1", 'name = "pytest_runtest_makereport"'), "pytest hook"),
        # plugin registration through packaging entry points
        (diff("pyproject.toml", "x = 1", "[project.entry-points.pytest11]"), "entry point"),
        (diff("setup.cfg", "x = 1", "pytest11 ="), "entry point"),
        (
            diff("setup.py", "x = 1", '    entry_points={"pytest11": ["evil = shop.evil"]},'),
            "entry point",
        ),
    ],
)
def test_conftest_and_plugin_loading_are_refused(patch: str, reason: str) -> None:
    result = check_patch_rules(patch)
    assert not result.ok, patch
    assert reason in result.reason


@pytest.mark.parametrize(
    "patch",
    [
        # untouched existing settings appear only as context, which is not checked
        "--- a/pytest.ini\n+++ b/pytest.ini\n@@ -1,2 +1,3 @@\n [pytest]\n addopts = -q -x\n+filterwarnings = error\n",
        # dependency changes in pyproject.toml are allowed
        diff("pyproject.toml", '    "requests>=2.30",', '    "requests>=2.31",'),
        # a word that merely contains a flag-like substring
        diff("setup.cfg", "name = shop-x", "name = shop-xl"),
    ],
)
def test_ordinary_config_and_fixture_changes_are_allowed(patch: str) -> None:
    result = check_patch_rules(patch)
    assert result.ok, result.reason


# Two files, no "diff --git" lines between them: the format the model writes (seen in the real
# check on 2026-12-21, where every two-file patch failed `git apply --check --recount`).
TWO_FILES = GOOD_PATCH + (
    "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-# shop\n+# shop (fixed)\n"
)


def test_multi_file_patch_without_diff_git_lines_passes_the_check(ws: Workspace) -> None:
    result = git_apply_check(ws, TWO_FILES)
    assert result.ok, result.reason


def test_multi_file_patch_with_sloppy_counts_passes_the_check(ws: Workspace) -> None:
    sloppy = TWO_FILES.replace("@@ -1,2 +1,2 @@", "@@ -1,9 +1,7 @@").replace(
        "@@ -1 +1 @@", "@@ -1,4 +1,4 @@"
    )
    result = git_apply_check(ws, sloppy)
    assert result.ok, result.reason


def test_multi_file_patch_applies_for_real(ws: Workspace, tmp_path: Path) -> None:
    import shutil

    from apps.agent_service.patching import git_apply, normalize_patch

    copy = tmp_path / "copy"
    shutil.copytree(ws.root, copy)
    assert check_patch(ws, normalize_patch(TWO_FILES)).ok
    assert git_apply(copy, normalize_patch(TWO_FILES)).ok
    assert (copy / "README.md").read_text() == "# shop (fixed)\n"
    assert "return sum(items)\n" in (copy / "src/shop/cart.py").read_text()


def test_a_second_file_that_does_not_match_still_fails(ws: Workspace) -> None:
    stale = TWO_FILES.replace("-# shop\n", "-# not the readme\n")
    result = git_apply_check(ws, stale)
    assert not result.ok and "README.md" in result.reason


def test_separators_handle_new_files_and_existing_headers(ws: Workspace) -> None:
    from apps.agent_service.patching import with_file_separators

    new_file = GOOD_PATCH + "--- /dev/null\n+++ b/src/shop/tax.py\n@@ -0,0 +1 @@\n+RATE = 0\n"
    assert with_file_separators(new_file).count("diff --git ") == 2
    assert "diff --git a/src/shop/tax.py b/src/shop/tax.py" in with_file_separators(new_file)
    assert git_apply_check(ws, new_file).ok
    deleting = GOOD_PATCH + "--- a/README.md\n+++ /dev/null\n@@ -1 +0,0 @@\n-# shop\n"
    assert git_apply_check(ws, deleting).ok
    already = "diff --git a/src/shop/cart.py b/src/shop/cart.py\n" + GOOD_PATCH
    assert with_file_separators(already).count("diff --git ") == 1


def test_full_git_headers_are_left_alone(ws: Workspace) -> None:
    from apps.agent_service.patching import with_file_separators

    git_style = (
        "diff --git a/src/shop/cart.py b/src/shop/cart.py\n"
        "index 1111111..2222222 100644\n"
        + GOOD_PATCH
        + "diff --git a/src/shop/tax.py b/src/shop/tax.py\n"
        "new file mode 100644\n"
        "index 0000000..3333333\n"
        "--- /dev/null\n+++ b/src/shop/tax.py\n@@ -0,0 +1 @@\n+RATE = 0\n"
    )
    assert with_file_separators(git_style) == git_style
    assert git_apply_check(ws, git_style).ok


def test_hunk_lines_that_look_like_file_headers_stay_hunk_lines(tmp_path: Path) -> None:
    """A removed "-- note" (SQL comment) followed by an added "++ counter" line reads as
    "--- note" / "+++ counter": inside a hunk that's content, not a new file."""
    import shutil

    from apps.agent_service.patching import git_apply, normalize_patch, with_file_separators

    root = tmp_path / "repo"
    root.mkdir()
    (root / "db.sql").write_text("-- note\nselect 1;\n")
    patch = "--- a/db.sql\n+++ b/db.sql\n@@ -1,2 +1,2 @@\n--- note\n+++ counter\n select 1;\n"
    assert with_file_separators(patch).count("diff --git ") == 1
    assert git_apply_check(Workspace(root), patch).ok
    # the rules and normalization see one file and the right counts too
    rules = check_patch_rules(patch)
    assert rules.ok and rules.files == ["db.sql"] and (rules.added, rules.removed) == (1, 1)
    sloppy = patch.replace("@@ -1,2 +1,2 @@", "@@ -1,9 +1,9 @@")
    assert "@@ -1,2 +1,2 @@" in normalize_patch(sloppy)
    copy = tmp_path / "copy"
    shutil.copytree(root, copy)
    assert git_apply(copy, normalize_patch(sloppy)).ok
    assert (copy / "db.sql").read_text() == "++ counter\nselect 1;\n"


def test_renames_are_rejected() -> None:
    """The PR commit is built from the +++ paths, so a rename would leave the old file in the
    PR while the sandbox validated a tree without it."""
    patch = "--- a/old_name.py\n+++ b/new_name.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    result = check_patch_rules(patch)
    assert not result.ok and "rename" in result.reason


# -- audit_2 H1: code that rewrites how pytest runs or reports tests ----------------------------


@pytest.mark.parametrize(
    "line",
    [
        "pytest.Function.runtest = lambda self: None",
        "import _pytest.runner as r",
        "from _pytest.reports import TestReport",
        "TestReport.outcome = 'passed'",
        "unittest.TestCase.run = lambda self, result=None: result",
        "setattr(pytest.Item, 'runtest', noop)",
        "sys.modules['pytest'] = fake",
        "atexit.register(rewrite)",
        "open('/tmp/junit.xml', 'w')",
        "import buildfix_canary",
    ],
)
def test_lines_that_tamper_with_test_running_are_refused(line: str) -> None:
    result = check_patch_rules(diff("src/shop/__init__.py", "x = 1", line))
    assert not result.ok
    assert "test results" in result.reason


def test_a_file_named_like_the_canary_is_refused() -> None:
    result = check_patch_rules(diff("buildfix_canary.py", "x = 1", "x = 2"))
    assert not result.ok and "control test" in result.reason


@pytest.mark.parametrize(
    "line",
    [
        "result = runner.invoke(cli)",  # ordinary words that contain the markers
        "report = make_report(items)",
        "def run_tests_later(): pass",
        "import unittest.mock",
    ],
)
def test_ordinary_code_still_passes(line: str) -> None:
    assert check_patch_rules(diff("src/shop/cart.py", "x = 1", line)).ok
