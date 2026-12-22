"""Deterministic parsing of GitHub Actions job logs (PLAN Phase 2).

Pulls out the failed step, its command, error lines, repo-relative file paths and failing
pytest node IDs, and builds a bounded excerpt around the errors for the LLM.
"""

import re
from dataclasses import dataclass, field

_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_GROUP_RUN = re.compile(r"^##\[group\](Run .+)$")
_RUNNER_PREFIX = re.compile(r"^(?:/home/runner/work|/Users/runner/work|/__w)/[^/]+/[^/]+/")

_PY_FILE = r"[\w./-]+\.py"
_TRACEBACK_FILE = re.compile(rf'File "({_PY_FILE})", line \d+')
_FILE_LINE = re.compile(rf"(?<![\w./-])(/?{_PY_FILE}):\d+")
_NODE_ID = re.compile(rf"(?<![\w./-])({_PY_FILE})::[\w\[\]\-.:]+")
# pytest's short summary: "FAILED path.py::test - msg", "ERROR path.py::test - msg", and for a
# module that failed to collect, "ERROR path.py - msg" (no "::").
_FAILED_TEST = re.compile(rf"^(?:FAILED|ERROR) ({_PY_FILE}(?:::[^\s]+)?)(?=\s|$)")
# With subtests (pytest >= 9 or pytest-subtests): "SUBFAILED(params) path::Class::test - msg".
# The parent test is what fails; its parameters can contain anything but ") ".
_SUBFAILED_TEST = re.compile(rf"^SUBFAILED\(.*?\) ({_PY_FILE}::[^\s]+)(?=\s|$)")

_ERROR_LINE = re.compile(
    r"""(?x)
    ^E\s{2,}                           # pytest assertion / exception detail
    | ^\#\#\[error\]                   # GitHub step failure
    | ^(?:SUB)?(?:FAILED|ERROR)[\s(]   # pytest summary (subtests too)
    | \b\w*(?:Error|Exception|Exit)\b:  # Python exceptions
    | ^[\w./-]+\.py:\d+:\d+:\s[A-Z]+\d+ # ruff / flake8
    | ^[\w./-]+\.py:\d+:\s(?:error|warning):  # mypy
    """
)

_CONTEXT_BEFORE = 30
_CONTEXT_AFTER = 10
_MAX_ERROR_LINES = 60


@dataclass
class ParsedLog:
    excerpt: str
    failed_step: str | None = None
    command: str | None = None
    error_lines: list[str] = field(default_factory=list)
    file_paths: list[str] = field(default_factory=list)
    failing_tests: list[str] = field(default_factory=list)
    # Modules that failed to collect (also in failing_tests, as a node ID without "::").
    collection_errors: list[str] = field(default_factory=list)


def clean_line(line: str) -> str:
    return _ANSI.sub("", _TIMESTAMP.sub("", line.rstrip("\r")))


def normalize_path(raw: str) -> str | None:
    """Map a log path to a repo-relative path, or None if it isn't inside the repo."""
    path = _RUNNER_PREFIX.sub("", raw)
    if path.startswith("/") or ".." in path.split("/") or "site-packages" in path:
        return None
    return path.removeprefix("./") or None


def _add_unique(items: list[str], value: str | None) -> None:
    if value and value not in items:
        items.append(value)


def _bounded_excerpt(lines: list[str], hits: list[int], max_chars: int) -> str:
    if hits:
        keep: set[int] = set()
        for i in hits:
            keep.update(range(max(0, i - _CONTEXT_BEFORE), min(len(lines), i + _CONTEXT_AFTER + 1)))
        chunks: list[str] = []
        previous = -2
        for i in sorted(keep):
            if i != previous + 1 and chunks:
                chunks.append("…")
            chunks.append(lines[i])
            previous = i
        text = "\n".join(chunks)
    else:
        text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    tail = text[-max_chars:]
    newline = tail.find("\n")
    return tail[newline + 1 :] if 0 <= newline < len(tail) - 1 else tail


def parse_job_log(text: str, *, max_excerpt_chars: int = 40_000) -> ParsedLog:
    lines = [clean_line(line) for line in text.splitlines()]
    parsed = ParsedLog(excerpt="")
    current_step: str | None = None
    hits: list[int] = []

    for index, line in enumerate(lines):
        group = _GROUP_RUN.match(line)
        if group:
            current_step = group.group(1).strip()
            continue
        if line.startswith("##[error]") and parsed.failed_step is None and current_step:
            parsed.failed_step = current_step
            parsed.command = current_step.removeprefix("Run ").strip()

        if _ERROR_LINE.search(line):
            hits.append(index)
            if len(parsed.error_lines) < _MAX_ERROR_LINES:
                _add_unique(parsed.error_lines, line.strip() if not line.startswith("E ") else line)

        failed = _FAILED_TEST.match(line) or _SUBFAILED_TEST.match(line)
        if failed:
            _add_unique(parsed.failing_tests, failed.group(1))
            if "::" not in failed.group(1):
                _add_unique(parsed.collection_errors, failed.group(1))

        for pattern in (_TRACEBACK_FILE, _FILE_LINE, _NODE_ID):
            for match in pattern.finditer(line):
                _add_unique(parsed.file_paths, normalize_path(match.group(1)))

    parsed.excerpt = _bounded_excerpt(lines, hits, max_excerpt_chars)
    return parsed
