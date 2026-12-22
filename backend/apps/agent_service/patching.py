"""Patch rules (SPEC §3.5) and a dry-run `git apply --check`.

`git` here is our own binary, run with an argument list (no shell), a timeout, an empty
config and no hooks. `--check` only tests whether the diff applies; no repo code runs.
"""

import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .redact import SECRET_FILE_NAMES
from .workspace import Workspace

GIT_TIMEOUT_SECONDS = 30

_SKIP_MARKERS = re.compile(
    r"pytest\.mark\.(?:skip|skipif|xfail)|pytest\.(?:skip|xfail|importorskip|exit)\(|"
    r"@unittest\.skip|unittest\.SkipTest|\.skipTest\(|\b__test__\s*=\s*False"
)
# Code that can rewrite pytest's own results (report outcomes, exit status) or load plugins
# that do. Checked in every Python file the patch adds lines to: any module can be a plugin.
_PYTEST_HOOK = re.compile(
    r"^\s*(?:async\s+)?def\s+pytest_\w+\s*\(|\bhookimpl\b|"
    r"[\"']pytest_\w*"  # a hook name built or registered at run time (audit_1 H2)
)
# Code that rewrites how tests run or are reported, from any module the tests import (audit_2 H1):
# pytest's and unittest's internals, swapping modules, exit-time rewrites of the JUnit report,
# and BuildFix's own control test. The sandbox's control test catches generic tampering; this
# refuses the obvious forms before they run.
_TAMPER = re.compile(
    r"\b_pytest\b|\bpytest\.(?:Function|Item|Class|Module|Package|Session|Config|CallInfo)\b|"
    r"\.runtest\b|[\"']runtest[\"']|\bTestReport\b|\bCallInfo\b|"
    r"\bunittest\.(?:TestCase\.run|TestResult|TextTestResult)\b|\bsys\.modules\s*\[|"
    r"\batexit\b|junit|buildfix_canary"
)
# Packaging metadata that registers a module as a pytest plugin once installed (audit_1 H2).
_PLUGIN_ENTRY_POINT = re.compile(r"\bpytest11\b")
_PACKAGING_FILES = {"pyproject.toml", "setup.cfg", "setup.py"}
_PYTEST_PLUGINS = re.compile(r"\bpytest_plugins\b")
_TEST_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w*)\s*\(")
_ASSERTION = re.compile(r"^\s*(?:assert\b|self\.assert\w+\(|pytest\.raises\()")
# Ways to stop tests from being collected or run, in pytest's config files.
_DESELECT = re.compile(
    r"collect_ignore|--deselect|--ignore(?:-glob)?\b|pytest_collection_modifyitems|"
    r"pytest_ignore_collect|pytest_deselected"
)
_PYTEST_CONFIG = {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}
_INI_FILES = _PYTEST_CONFIG - {"conftest.py"}
# Settings and command-line flags that change which tests run or how a run ends. Only added
# lines are checked, so a repository's existing configuration is left alone.
_SELECTION = re.compile(
    r"\b(?:addopts|testpaths|python_files|python_classes|python_functions|norecursedirs|"
    r"confcutdir|rootdir|required_plugins)\b|"
    r"(?<![\w-])(?:-p|-x|-k|-m|-c|--maxfail|--exitfirst|--deselect|--ignore(?:-glob)?|"
    r"--co|--collect-only|--lf|--last-failed|--sw|--stepwise|--runxfail)(?![\w-])"
)
_SECRET_NAMES = SECRET_FILE_NAMES


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")


def is_file_header(lines: list[str], i: int) -> bool:
    """A file header is ``--- old`` then ``+++ new`` then a ``@@`` hunk header. Hunk content
    never starts with ``@@``, so a removed ``-- x`` line followed by an added ``++ y`` line
    (``--- x`` / ``+++ y`` in the diff) is never mistaken for a new file, whatever the hunk
    counts say."""
    return (
        lines[i].startswith("--- ")
        and i + 2 < len(lines)
        and lines[i + 1].startswith("+++ ")
        and lines[i + 2].startswith("@@")
    )


def normalize_patch(patch: str) -> str:
    """Return the diff with correct hunk line counts and a trailing newline.

    Models often get the ``@@ -a,b +c,d @@`` counts wrong (and drop the leading space on blank
    context lines). ``git apply --recount`` tolerates that, but the stored patch must be a valid
    standard diff for people and later phases.
    """
    lines = patch.strip("\n").splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        header = _HUNK.match(lines[i])
        if not header:
            out.append(lines[i])
            i += 1
            continue
        body: list[str] = []
        i += 1
        while i < len(lines) and not (
            _HUNK.match(lines[i]) or lines[i].startswith("diff --git ") or is_file_header(lines, i)
        ):
            line = lines[i]
            body.append(" " if line == "" else line)
            i += 1
        old = sum(1 for line in body if line[:1] in (" ", "-"))
        new = sum(1 for line in body if line[:1] in (" ", "+"))
        out.append(f"@@ -{header.group(1)},{old} +{header.group(2)},{new} @@{header.group(3)}")
        out.extend(body)
    return "\n".join(out) + "\n"


def _file_line_count(workspace: Workspace, path: str) -> int | None:
    """Lines in a workspace file, or None if it is missing, outside the root or unreadable."""
    try:
        target = workspace.resolve(path)
    except Exception:  # noqa: BLE001 - any confinement error means "don't touch"
        return None
    if target.is_symlink() or not target.is_file():
        return None
    try:
        return len(target.read_bytes().splitlines())
    except OSError:
        return None


def trim_eof_context(workspace: Workspace, patch: str) -> str:
    """Drop blank context lines that a hunk claims exist past the end of its file.

    Models often end a hunk with an extra blank context line the file doesn't have, so the
    hunk can't match. Only trailing *blank* context lines beyond the file's last line are
    removed; anything else is left for ``git apply`` to judge. Expects a normalized patch.
    """
    lines = patch.strip("\n").splitlines()
    out: list[str] = []
    current: str | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if is_file_header(lines, i):
            current = _strip_prefix(line[4:].split("\t")[0])
        header = _HUNK.match(line)
        if not header:
            out.append(line)
            i += 1
            continue
        body: list[str] = []
        i += 1
        while i < len(lines) and not (
            _HUNK.match(lines[i]) or lines[i].startswith("diff --git ") or is_file_header(lines, i)
        ):
            body.append(lines[i])
            i += 1
        total = _file_line_count(workspace, current) if current else None
        if total is not None:
            old = sum(1 for b in body if b[:1] in (" ", "-"))
            excess = int(header.group(1)) + old - 1 - total
            while excess > 0 and body and body[-1].strip() == "" and body[-1][:1] == " ":
                body.pop()
                excess -= 1
        out.append(line)
        out.extend(body)
    return normalize_patch("\n".join(out))


@dataclass
class PatchCheck:
    ok: bool
    reason: str = ""
    files: list[str] = field(default_factory=list)
    added: int = 0
    removed: int = 0


def _strip_prefix(raw: str) -> str | None:
    raw = raw.split("\t")[0].strip()
    if raw == "/dev/null":
        return None
    if raw.startswith(("a/", "b/")):
        return raw[2:]
    return raw


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        "tests" in p.parts[:-1]
        or "test" in p.parts[:-1]
        or p.name.startswith("test_")
        or p.name.endswith("_test.py")
        or p.name == "conftest.py"
    )


_MODE_LINE = re.compile(r"^(old mode|new mode|new file mode|deleted file mode) (\d+)\s*$", re.M)
_INDEX_MODE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+ (\d+)\s*$", re.M)
_REGULAR = "100644"


def _mode_problem(patch: str) -> str:
    """Only regular, non-executable files may be added, changed or removed: no symlinks
    (120000), submodules (160000), executable files or mode changes."""
    for match in _MODE_LINE.finditer(patch):
        kind, mode = match.group(1), match.group(2)
        if kind in ("old mode", "new mode"):
            return "file mode changes are not allowed"
        if mode == "120000":
            return "symlinks are not allowed"
        if mode == "160000":
            return "submodules are not allowed"
        if kind == "new file mode" and mode != _REGULAR:
            return f"new files must be regular files (mode {_REGULAR}), not {mode}"
    for match in _INDEX_MODE.finditer(patch):
        if match.group(1) in ("120000", "160000"):
            return "symlinks and submodules can't be changed"
    return ""


def check_patch_rules(
    patch: str,
    *,
    max_files: int = 5,
    max_lines: int = 200,
    allow_ci: bool = False,
    allow_workflows: bool = False,
) -> PatchCheck:
    if not patch.strip():
        return PatchCheck(False, "patch is empty")
    if "GIT binary patch" in patch or re.search(r"^Binary files ", patch, re.M):
        return PatchCheck(False, "binary changes are not allowed")
    mode_problem = _mode_problem(patch)
    if mode_problem:
        return PatchCheck(False, mode_problem)

    files: list[str] = []
    deleted: list[str] = []
    added: list[tuple[str, str]] = []  # (path, line)
    removed: list[tuple[str, str]] = []
    old_path: str | None = None
    current = ""
    in_hunk = False
    patch_lines = patch.splitlines()
    headers = {i for i in range(len(patch_lines)) if is_file_header(patch_lines, i)}
    for index, line in enumerate(patch_lines):
        if index in headers:
            old_path = _strip_prefix(line[4:])
            in_hunk = False
        elif index - 1 in headers:  # the +++ line of a file header
            new_path = _strip_prefix(line[4:])
            if old_path and new_path and old_path != new_path:
                return PatchCheck(
                    False, f"renames are not supported (rename {old_path} to {new_path})"
                )
            path = new_path or old_path
            current = path or ""
            if path and path not in files:
                files.append(path)
            if new_path is None and old_path:
                deleted.append(old_path)
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            added.append((current, line[1:]))
        elif in_hunk and line.startswith("-"):
            removed.append((current, line[1:]))
    added_lines = [line for _, line in added]
    removed_lines = [line for _, line in removed]

    if not files:
        return PatchCheck(False, "no files found in the diff")
    result = PatchCheck(True, files=files, added=len(added_lines), removed=len(removed_lines))

    for path in files:
        pure = PurePosixPath(path)
        if path.startswith("/") or ".." in pure.parts or path.startswith("~"):
            return _fail(result, f"path is outside the repository: {path}")
        if pure.parts[0] == ".github" and not allow_ci:
            return _fail(result, f"changes to CI configuration are not allowed: {path}")
        if pure.parts[:2] == (".github", "workflows") and not allow_workflows:
            # audit_1 H3: a pushed workflow change runs with the repository's secrets before
            # anyone reviews the PR. Off unless BUILDFIX_ALLOW_WORKFLOW_CHANGES is set.
            return _fail(
                result,
                f"changes to workflow files are not allowed: {path} (fix the code instead; "
                "describe any needed CI change in the explanation)",
            )
        if _SECRET_NAMES.match(pure.name):
            return _fail(result, f"changes to secret or key files are not allowed: {path}")
        if pure.name.startswith("buildfix_canary"):
            return _fail(result, f"{path} would shadow BuildFix's control test")

    if any(_SKIP_MARKERS.search(line) for line in added_lines):
        return _fail(result, "patch would disable tests (skip/xfail)")
    for path in deleted:
        if is_test_path(path):
            return _fail(result, f"patch removes test file {path}")
    removed_tests = Counter(m.group(1) for line in removed_lines if (m := _TEST_DEF.match(line)))
    added_tests = Counter(m.group(1) for line in added_lines if (m := _TEST_DEF.match(line)))
    lost = removed_tests - added_tests
    if lost:
        return _fail(result, f"patch removes test functions: {', '.join(sorted(lost))}")
    for path in files:  # changing an assertion is fine; dropping one weakens the test
        if not is_test_path(path):
            continue
        before = sum(1 for p, line in removed if p == path and _ASSERTION.match(line))
        after = sum(1 for p, line in added if p == path and _ASSERTION.match(line))
        if before > after:
            return _fail(result, f"patch removes assertions from tests in {path}")
    for path, line in added:
        name = PurePosixPath(path).name
        if name.endswith(".py") and _PYTEST_HOOK.search(line):
            return _fail(
                result, f"patch adds a pytest hook, which could change test results ({path})"
            )
        if name.endswith(".py") and _TAMPER.search(line):
            return _fail(
                result,
                f"patch changes how tests are run or reported, which could change test results "
                f"({path})",
            )
        if name.endswith(".py") and _PYTEST_PLUGINS.search(line):
            return _fail(
                result, f"patch adds pytest_plugins, which could change test results ({path})"
            )
        if name in _PYTEST_CONFIG and _DESELECT.search(line):
            return _fail(result, f"patch would stop tests from being collected or run ({path})")
        if name in _INI_FILES and _SELECTION.search(line):
            return _fail(result, f"patch changes pytest's test selection or execution ({path})")
        if name in _PACKAGING_FILES and _PLUGIN_ENTRY_POINT.search(line):
            return _fail(result, f"patch registers a pytest plugin entry point (pytest11) ({path})")

    # pytest loads every conftest.py on its own, and code there can change any test's result in
    # ways a line check can't see (audit_1 H2). BuildFix never changes them.
    for path in files:
        if PurePosixPath(path).name == "conftest.py":
            return _fail(
                result,
                f"patch changes {path}; BuildFix doesn't change conftest.py files, which pytest "
                "loads automatically and which can alter test results",
            )

    if len(files) > max_files:
        return _fail(result, f"patch touches {len(files)} files (limit {max_files})")
    if result.added + result.removed > max_lines:
        return _fail(
            result, f"patch changes {result.added + result.removed} lines (limit {max_lines})"
        )
    return result


def _fail(result: PatchCheck, reason: str) -> PatchCheck:
    result.ok = False
    result.reason = reason
    return result


_EXTENDED_HEADER = (
    "index ",
    "old mode ",
    "new mode ",
    "new file mode ",
    "deleted file mode ",
    "similarity index ",
    "dissimilarity index ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
)


def _has_git_header(lines: list[str]) -> bool:
    """Whether the file header about to be added already follows a ``diff --git`` line
    (possibly with git's extended header lines, like ``index``, in between)."""
    for line in reversed(lines):
        if line.startswith("diff --git "):
            return True
        if not line.startswith(_EXTENDED_HEADER):
            return False
    return False


def with_file_separators(patch: str) -> str:
    """Put a ``diff --git`` line before every file header that lacks one.

    ``git apply --recount`` ends a hunk only at the next ``@@`` or ``diff `` line, so in a
    multi-file patch written without ``diff --git`` lines (as models write them) the next
    file's ``--- a/...`` header would be counted as a removed line and the hunk would no
    longer match. File headers are found with ``is_file_header``.
    """
    lines = patch.splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        is_header = is_file_header(lines, i) and not _has_git_header(out)
        if is_header:
            old_path = _strip_prefix(line[4:])
            new_path = _strip_prefix(lines[i + 1][4:])
            a = old_path or new_path
            b = new_path or old_path
            if a and b:
                out.append(f"diff --git a/{a} b/{b}")
                # with a diff --git line, git needs these to create or delete a file
                if old_path is None:
                    out.append("new file mode 100644")
                elif new_path is None:
                    out.append("deleted file mode 100644")
        out.append(line)
    return "\n".join(out) + ("\n" if patch.endswith("\n") or out else "")


def _git_apply(root: Path, patch: str, *args: str) -> PatchCheck:
    git = shutil.which("git")
    if git is None:
        return PatchCheck(False, "git is not installed on this worker")
    with tempfile.TemporaryDirectory(prefix="buildfix-git-") as scratch:
        patch_file = Path(scratch) / "fix.patch"
        patch = with_file_separators(patch)
        patch_file.write_text(patch if patch.endswith("\n") else patch + "\n")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": scratch,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                [git, "apply", *args, "--whitespace=nowarn", str(patch_file)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return PatchCheck(False, "git apply timed out")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().replace(scratch, "")[:2000]
        return PatchCheck(False, f"patch does not apply: {detail}")
    return PatchCheck(True)


def git_apply_check(workspace: Workspace, patch: str) -> PatchCheck:
    """Dry-run the patch against the workspace. Never modifies files."""
    return _git_apply(workspace.root, patch, "--check", "--recount")


def git_apply(root: Path, patch: str) -> PatchCheck:
    """Really apply a (normalized) patch to a copy of the workspace, with plain ``git apply``."""
    return _git_apply(root, patch)


def check_patch(
    workspace: Workspace,
    patch: str,
    *,
    max_files: int = 5,
    max_lines: int = 200,
    allow_ci: bool = False,
    allow_workflows: bool = False,
) -> PatchCheck:
    rules = check_patch_rules(
        patch,
        max_files=max_files,
        max_lines=max_lines,
        allow_ci=allow_ci,
        allow_workflows=allow_workflows,
    )
    if not rules.ok:
        return rules
    applied = git_apply_check(workspace, patch)
    if not applied.ok:
        applied.files, applied.added, applied.removed = rules.files, rules.added, rules.removed
        return applied
    return rules
