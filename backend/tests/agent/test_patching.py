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
    ],
)
def test_rule_violations(patch: str, reason: str) -> None:
    result = check_patch_rules(patch)
    assert not result.ok
    assert reason in result.reason


def test_ci_changes_allowed_when_root_cause_is_ci() -> None:
    assert check_patch_rules(diff(".github/workflows/ci.yml", "a", "b"), allow_ci=True).ok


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
