"""Turning a validated fix into a branch and a pull request (SPEC §3.7, PLAN Phase 4).

Code decides every step. The commit is built with GitHub's Git Data API on top of the failing
commit, on a new ``buildfix/...`` branch, so nothing is pushed with git and no token touches
disk. Model-written text only appears in the PR body, redacted and with @mentions
neutralized. One PR per investigation; a crash between steps is safe to re-run.
"""

import re
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any

from django.conf import settings

from apps.github_integration.client import BOT_BRANCH_PREFIX, GitHubError, RefExists
from apps.investigations.models import Investigation, ProposedFix, ValidationStatus
from apps.pull_requests.models import PullRequest

from .patching import check_patch_rules, git_apply
from .redact import redact, redact_code

MAX_BODY_CHARS = 60_000  # GitHub's limit is 65,536
MAX_OUTPUT_CHARS = 4_000
MAX_LISTED_TESTS = 50
PREEXISTING_WARNING = (
    "> [!WARNING]\n"
    "> This PR fixes the targeted CI failures, but the repository's test suite remains failing "
    "due to pre-existing failures. The PR's CI checks may remain red."
)
_MENTION = re.compile(r"(?<![\w@./-])@(?=[A-Za-z0-9])")  # @user, @org/team; not e-mail addresses
_TRUNCATED = "\n\n_…truncated. Full details are in BuildFix._"


class PullRequestError(GitHubError):
    """A readable reason the PR could not be opened (shown as the investigation's reason)."""


def neutralize_mentions(text: str) -> str:
    """Stop model or log text from pinging people: ``@name`` becomes ``@\u200bname``."""
    return _MENTION.sub("@\u200b", text)


def _safe(text: str | None) -> str:
    return neutralize_mentions(redact(text or "")).strip()


def branch_name(investigation: Investigation) -> str:
    base = f"{BOT_BRANCH_PREFIX}{investigation.pk}-{investigation.commit_sha[:7]}"
    return base if investigation.run_number <= 1 else f"{base}-r{investigation.run_number}"


def title(investigation: Investigation, fix: ProposedFix | None = None) -> str:
    what = _safe(investigation.error_type) or "CI failure"
    where = _safe(investigation.workflow_name) or "CI"
    # audit_2 M1 (a): every fixed target only reached its skip; nothing was seen to pass.
    note = (
        " (tests skipped, not verified)"
        if fix is not None and (fix.validation_report or {}).get("targets_only_skipped")
        else ""
    )
    return f"BuildFix: fix {what} in {where}"[: 200 - len(note)] + note


def _fenced(text: str, lang: str = "") -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text.rstrip()}\n{fence}"


def _run_line(label: str, run: Any) -> str:
    if run is None:
        return f"- {label}: not run"
    junit = run.junit or {}
    counts = (
        f"{junit.get('tests', 0)} tests, {junit.get('failures', 0)} failed, "
        f"{junit.get('errors', 0)} errors"
        if junit
        else "no test report"
    )
    return f"- {label}: exit {run.exit_code} ({counts})"


def _code(text: str) -> str:
    """Inline code that stays inert whatever backticks the (repository-controlled) name has."""
    text = redact(text)
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if longest else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _test_list(title: str, names: list[str], note: str = "") -> str:
    if not names:
        return ""
    lines = [f"- {_code(n)}" for n in names[:MAX_LISTED_TESTS]]
    if len(names) > MAX_LISTED_TESTS:
        lines.append(f"- …and {len(names) - MAX_LISTED_TESTS} more")
    return f"### {title}\n\n" + (f"{note}\n\n" if note else "") + "\n".join(lines)


def _side(label: str, counts: dict[str, Any]) -> str:
    if not counts.get("ran"):
        return f"- {label}: not run"
    exit_text = f"exit {counts.get('exit_code')}"
    if "tests" not in counts:
        return f"- {label}: {exit_text} (no per-test report)"
    return f"- {label}: {exit_text}, {counts.get('failed', 0)} of {counts['tests']} tests failed"


REMAINING_NOTE = (
    "These already failed the same way without the fix and still fail. The PR does not modify "
    "the remaining failing tests or their associated fixtures. Changes to shared production code "
    "may still affect them."
)
BASIS = {
    "targets": "Basis: the target tests failed without the fix and pass with it, and every test "
    "that ran without the fix still runs.",
    "whole_check": "Basis: CI's log named no failing tests, so there are no target tests. The "
    "check failed without the fix (with test failures in the sandbox report) and the whole "
    "collected suite passes with it.",
    "exit_code": "Basis: the check (not pytest, so no per-test report) failed without the fix "
    "and exits 0 with it.",
}


def validation_sections(fix: ProposedFix) -> list[str]:
    """Test-level results from the validation report. Nothing is listed that wasn't captured."""
    report = fix.validation_report or {}
    if not report.get("policy_version"):
        return []
    fixed = list(report.get("targets_fixed", []))
    remaining = list(report.get("preexisting_failures", []))
    new = list(report.get("new_failures", []))
    not_reproduced = list(report.get("ci_not_reproduced", []))
    summary = [
        "### Validation summary",
        _side("Baseline (without the fix)", report.get("baseline", {})),
        _side("Patched (with the fix)", report.get("patched", {})),
        f"- New failures introduced: {len(new) if new else 'none'}",
        f"- Target failures resolved: {len(fixed)}",
        f"- Pre-existing failures remaining: {len(remaining)}",
    ]
    parts = ["\n".join(summary)]
    basis = BASIS.get(str(report.get("basis", "")))
    if basis:
        parts.append(basis)
    if fix.validation_status == ValidationStatus.PASSED:
        parts.append("The whole check passes with the fix.")
    if report.get("targets_only_skipped"):  # audit_2 M1 (a)
        parts.append(
            "**Not verified.** No target test was seen to pass: every one ends skipped by the "
            "project's own conditions with the fix. Treat this fix as unverified and check each "
            "skip reason."
        )
    parts += [
        _test_list("Target failures fixed", fixed, "Failed without the fix and pass with it:"),
        _test_list("Pre-existing failures remaining", remaining, REMAINING_NOTE),
    ]
    not_fixed = list(report.get("targets_not_fixed", []))
    if not_fixed:
        parts.append(
            _test_list(
                "Failures the fix leaves as they were",
                not_fixed,
                "CI reported these too, and the diagnosis named them, but they fail exactly as "
                "before and the fix doesn't touch them. They likely need an environment change "
                "(see the explanation above):",
            )
        )
    skipped = list(report.get("skipped_in_targets", []))
    if skipped:
        parts.append(
            _test_list(
                "Skipped by the project itself",
                skipped,
                "Claimed by the fix, but they end skipped by the project's own conditions (for "
                "example an optional dependency that isn't installed). The fix doesn't touch "
                "these tests, their conftest, fixtures or pytest settings; check the skip reason:",
            )
        )
    if not_reproduced:
        lines = [
            f"- {_code(str(item.get('test', '')))}: {_safe(str(item.get('reason', '')))}"
            for item in not_reproduced[:MAX_LISTED_TESTS]
        ]
        parts.append(
            "### CI failures not reproduced\n\n"
            "Reported as failing by CI but not failing in the sandbox without the fix, so this "
            "PR can't claim to fix them (environment-dependent or not matched):\n\n"
            + "\n".join(lines)
        )
    return [p for p in parts if p]


# audit_1 M3: additions a reviewer should look at twice. Reported, never refused.
_RISKY = (
    (
        re.compile(r"\b(?:subprocess|os\.system|os\.popen|os\.exec\w*|pty\.spawn)\b"),
        "runs a process",
    ),
    (
        re.compile(r"\b(?:socket|urllib|http\.client|requests|httpx|aiohttp|ftplib|smtplib)\b"),
        "makes network calls",
    ),
    (re.compile(r"\b(?:eval|exec|compile|__import__)\s*\("), "runs code built at run time"),
    (re.compile(r"\b(?:pickle|marshal)\.loads?\b"), "deserializes untrusted data"),
    (re.compile(r"\bos\.environ\b|\bgetenv\s*\("), "reads environment variables"),
)
_DEPENDENCY_FILES = re.compile(
    r"(?:^|/)(?:requirements[^/]*\.txt|pyproject\.toml|setup\.py|setup\.cfg|Pipfile|"
    r"poetry\.lock|uv\.lock)$"
)


def _patch_parts(patch: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Files a unified diff touches, and its added lines with their file."""
    files: list[str] = []
    added: list[tuple[str, str]] = []
    current = ""
    for line in patch.splitlines():
        if line.startswith("+++ "):
            current = line[4:].strip()
            current = current[2:] if current.startswith("b/") else current
            if current != "/dev/null" and current not in files:
                files.append(current)
        elif line.startswith("--- ") and line[4:].strip() != "/dev/null":
            continue
        elif line.startswith("+") and current:
            added.append((current, line[1:]))
    return files, added


def scope_sections(investigation: Investigation, fix: ProposedFix) -> list[str]:
    """Files outside the diagnosed cause, and risky additions (audit_1 M3)."""
    files, added = _patch_parts(fix.patch or "")
    affected = set(investigation.affected_files or [])
    outside = [f for f in files if f not in affected]
    parts: list[str] = []
    if affected and outside:
        parts.append(
            _test_list(
                "Changes outside the diagnosed cause",
                outside,
                "The root cause names other files; check why the fix also changes these:",
            )
        )
    notes: list[str] = []
    for pattern, label in _RISKY:
        hits = sorted({path for path, line in added if pattern.search(line)})
        if hits:
            notes.append(f"{label}: {', '.join(_code(h) for h in hits[:10])}")
    deps = [f for f in files if _DEPENDENCY_FILES.search(f)]
    if deps:
        notes.append(f"changes dependencies: {', '.join(_code(d) for d in deps)}")
    if notes:
        parts.append(
            "### Worth a close look\n\nThe fix adds code that:\n\n"
            + "\n".join(f"- {n}" for n in notes)
        )
    return parts


def _changed_tests_warning(files: list[str]) -> str:
    """audit_1 M2: the fix edits the test it makes pass. Shown first, before anything else."""
    if not files:
        return ""
    listed = ", ".join(_code(f) for f in files[:MAX_LISTED_TESTS])
    return (
        "> [!WARNING]\n"
        "> **This fix changes the failing test itself** "
        f"({listed}). The tests pass, but check whether the test was really wrong or whether the "
        "fix just makes it agree with the bug."
    )


def build_body(
    investigation: Investigation,
    fix: ProposedFix,
    *,
    baseline: Any,
    patched: Any,
    limit: int = MAX_BODY_CHARS,
) -> str:
    output = redact(fix.validation_output or "")[-MAX_OUTPUT_CHARS:]
    partial = fix.validation_status == ValidationStatus.PASSED_WITH_PREEXISTING_FAILURES
    changed_tests = list((fix.validation_report or {}).get("target_tests_changed", []))
    parts = [
        PREEXISTING_WARNING if partial else "",
        _changed_tests_warning(changed_tests),
        f"BuildFix investigated a failed run of **{_safe(investigation.workflow_name) or 'CI'}** "
        f"on `{_safe(investigation.branch) or '?'}` at `{investigation.commit_sha[:7]}` "
        f"(workflow run {investigation.workflow_run_id}).",
        "## Root cause",
        f"**{_safe(investigation.error_type) or 'Unknown error'}** "
        f"(confidence {investigation.confidence or 0:.2f}): {_safe(investigation.root_cause)}",
        _safe(investigation.explanation),
        "## Fix",
        _safe(fix.explanation),
        _fenced(redact_code(fix.patch), "diff"),
        *scope_sections(investigation, fix),
        "## Validation",
        "The failing check was run in an isolated sandbox:",
        _run_line("Without the fix", baseline),
        _run_line("With the fix", patched),
        *validation_sections(fix),
        "<details><summary>Sandbox output (with the fix)</summary>\n\n"
        + _fenced(neutralize_mentions(output))
        + "\n\n</details>",
        "---",
        "_Opened by BuildFix AI. Please review before merging: BuildFix never merges._",
    ]
    body = "\n\n".join(p for p in parts if p)
    if len(body) > limit:
        body = body[: max(0, limit - len(_TRUNCATED))] + _TRUNCATED
    return body[:limit]


def tree_entries(pristine_root: Path, patch: str) -> list[dict[str, Any]]:
    """Apply ``patch`` to a copy of the workspace and describe the changed files for GitHub."""
    rules = check_patch_rules(
        patch,
        max_files=50,
        max_lines=100_000,
        allow_ci=True,
        allow_workflows=settings.BUILDFIX_ALLOW_WORKFLOW_CHANGES,
    )
    if not rules.ok:  # already enforced before validation; checked again before writing to GitHub
        raise PullRequestError(f"Refusing to commit this patch: {rules.reason}")
    files = rules.files
    with tempfile.TemporaryDirectory(prefix="buildfix-pr-") as scratch:
        work = Path(scratch) / "repo"
        shutil.copytree(pristine_root, work, symlinks=True)
        applied = git_apply(work, patch)
        if not applied.ok:
            raise PullRequestError(f"The validated patch no longer applies: {applied.reason}")
        entries: list[dict[str, Any]] = []
        for path in files:
            target = work / path
            if target.is_symlink():
                raise PullRequestError(f"Refusing to commit a symlink: {path}")
            if not target.exists():
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                continue
            try:
                content = target.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise PullRequestError(f"Changed file is not UTF-8 text: {path}") from exc
            executable = bool(target.stat().st_mode & stat.S_IXUSR)
            entries.append(
                {
                    "path": path,
                    "mode": "100755" if executable else "100644",
                    "type": "blob",
                    "content": content,
                }
            )
    return entries


def open_pull_request(
    investigation: Investigation,
    fix: ProposedFix,
    github: Any,
    *,
    entries: list[dict[str, Any]],
    body: str,
) -> PullRequest:
    existing = PullRequest.objects.filter(investigation=investigation).first()
    if existing is not None:
        return existing
    repo = investigation.repository
    installation_id = repo.installation.installation_id
    full_name = repo.full_name
    branch = branch_name(investigation)
    base_branch = investigation.branch or repo.default_branch
    # GitHub requires the App's Workflows permission to write files under .github/workflows/.
    workflows = any(str(e["path"]).startswith(".github/workflows/") for e in entries)
    try:
        base = github.get_commit(installation_id, full_name, investigation.commit_sha)
        tree = github.create_tree(
            installation_id,
            full_name,
            base_tree=base.tree_sha,
            entries=entries,
            workflows=workflows,
        )
        message = (
            f"{title(investigation, fix)}\n\n"
            f"Validated in a sandbox by BuildFix AI for workflow run "
            f"{investigation.workflow_run_id}. Review before merging."
        )
        commit = github.create_commit(
            installation_id,
            full_name,
            message=message,
            tree=tree,
            parents=[base.sha],
            workflows=workflows,
        )
        try:
            github.create_ref(
                installation_id, full_name, branch=branch, sha=commit, workflows=workflows
            )
        except RefExists:
            current = github.get_ref_sha(installation_id, full_name, branch)
            found = github.get_commit(installation_id, full_name, current) if current else None
            if found is None or found.tree_sha != tree or found.parents != [base.sha]:
                raise PullRequestError(
                    f"Branch {branch} already exists with different content; leaving it alone."
                ) from None
        pr = github.find_open_pull(installation_id, full_name, branch) or github.create_pull(
            installation_id,
            full_name,
            title=title(investigation, fix),
            head=branch,
            base=base_branch,
            body=body,
            workflows=workflows,
        )
    except PullRequestError:
        raise
    except GitHubError as exc:
        if exc.status == 403 and workflows:
            raise PullRequestError(
                "GitHub refused to write this patch: it changes files under .github/workflows/, "
                "which needs the GitHub App's Workflows permission (read & write), accepted "
                "on the installation.",
                403,
            ) from exc
        if exc.status == 403:
            raise PullRequestError(
                "The GitHub App lacks write permission on this repository "
                "(Contents and Pull requests need read & write).",
                403,
            ) from exc
        raise
    return PullRequest.objects.create(
        investigation=investigation,
        proposed_fix=fix,
        number=pr.number,
        url=pr.url,
        branch_name=branch,
        base_branch=base_branch,
    )
