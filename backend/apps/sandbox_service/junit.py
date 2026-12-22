"""Per-test results from pytest's JUnit XML report (SPEC §3.6).

The sandbox runs pytest with ``-o junit_family=xunit1`` so every ``<testcase>`` carries the
test's ``file``. Together with ``classname`` and ``name`` that rebuilds the exact pytest node
ID, the identity used to compare the baseline and patched runs and to match CI's failing
tests. When the pieces don't line up, the test gets no identity (``node_id`` is None) and the
validation policy treats it as unknown, never as a match.

Only identities, outcomes and durations are kept: no failure messages or captured output.
A missing, truncated or malformed report is reported as such and never as an empty suite.
The report comes from repository code, so DTDs and entities are refused before parsing.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

from apps.agent_service.redact import redact

MAX_REPORT_BYTES = 5_000_000
MAX_TESTS = 20_000
MAX_ID_CHARS = 500
_DTD = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)
_SUMMARY_KEYS = ("tests", "failures", "errors", "skipped")
_NON_UTF8_DECL = re.compile(rb"encoding\s*=\s*[\"'](?!utf-?8[\"'])", re.IGNORECASE)


class ReportStatus(StrEnum):
    OK = "ok"
    MISSING = "missing"
    MALFORMED = "malformed"
    INCOMPLETE = "incomplete"  # truncated, or too many tests to keep
    AMBIGUOUS = "ambiguous"  # the same test identity appears twice


@dataclass
class Report:
    status: ReportStatus
    summary: dict[str, int] | None = None
    tests: list[dict[str, Any]] | None = None
    detail: str = ""
    # Outcomes of BuildFix's control test (audit_2 H1), kept out of ``tests``: honest runs give
    # ["skipped"] (one per pytest-xdist worker); [] when the run didn't include it.
    canary: list[str] = field(default_factory=list)


CANARY_NAME = "test_buildfix_canary_strict_xfail"
CANARY_FILE = "buildfix_canary.py"


def _is_canary(case: ET.Element) -> bool:
    return (
        case.get("name") == CANARY_NAME
        and case.get("classname", "") == ""
        and str(case.get("file", "")).endswith(CANARY_FILE)
    )


def node_id_for(file: str | None, classname: str, name: str) -> str | None:
    """Rebuild a pytest node ID from an xunit1 testcase, or None when it can't be trusted."""
    if not file or not name or not file.endswith(".py"):
        return None
    path = PurePosixPath(file)
    if path.is_absolute() or ".." in path.parts or file.startswith("~"):
        return None
    dotted = file[: -len(".py")].replace("/", ".")
    if classname == "" and name == dotted:  # a module that failed to collect
        node = file
    elif classname == dotted:
        node = f"{file}::{name}"
    elif classname.startswith(dotted + "."):
        classes = classname[len(dotted) + 1 :].split(".")
        if not all(classes):
            return None
        node = "::".join([file, *classes, name])
    else:
        collected = _collected_node(classname, name)
        if collected is None:
            return None
        node = collected
    if len(node) > MAX_ID_CHARS or any(ord(c) < 32 for c in node) or redact(node) != node:
        return None
    return node


_MODULE_PART = re.compile(r"^[a-z_][A-Za-z0-9_]*$")
_CLASS_PART = re.compile(r"^[A-Z][A-Za-z0-9_]*$")


def _collected_node(classname: str, name: str) -> str | None:
    """Field test itsdangerous: a test class inherited or imported from another test file is
    collected in one module (``classname``) while ``file`` names the module where its methods
    are written. pytest builds ``classname`` from the real node ID (path parts, then classes),
    so the module is everything before the first part that looks like a class (pytest's default
    ``Test*`` pattern starts with a capital). None when classname has no such shape."""
    parts = classname.split(".")
    split = next((i for i, part in enumerate(parts) if _CLASS_PART.match(part)), None)
    if not split or not all(_MODULE_PART.match(p) for p in parts[:split]):
        return None
    if not all(_CLASS_PART.match(p) or _MODULE_PART.match(p) for p in parts[split:]):
        return None
    return "::".join(["/".join(parts[:split]) + ".py", *parts[split:], name])


_TRACEBACK_TAIL = re.compile(r":\d+: ([A-Za-z_][\w.]*)\s*$")
_E_LINE = re.compile(r"^E\s+([A-Za-z_][\w.]*)(?::|\s*$)")
_EXCEPTION_NAME = re.compile(r"^[A-Za-z_][\w.]{0,99}$")


def _exception_type(text: str) -> str:
    """The exception class named in a failure's traceback, or "unknown". Nothing else from
    the (repository-controlled) failure text is kept."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    found = ""
    for line in reversed(lines):
        match = _TRACEBACK_TAIL.search(line)
        if match:
            found = match.group(1)
            break
    if not found:
        for line in reversed(lines):
            match = _E_LINE.match(line)
            if match:
                found = match.group(1)
                break
    if not found or not _EXCEPTION_NAME.match(found) or redact(found) != found:
        return "unknown"
    return found


def _error_kind(message: str) -> str:
    if message.startswith("collection failure"):
        return "collection"
    if message.startswith("failed on setup"):
        return "setup"
    if message.startswith("failed on teardown"):
        return "teardown"
    return "error"


def _outcome(case: ET.Element) -> tuple[str, dict[str, str] | None]:
    """Outcome plus a small failure fingerprint: what kind of failure and which exception."""
    tags = {child.tag: child for child in case}
    if "failure" in tags:
        return "failed", {"kind": "call", "exception": _exception_type(tags["failure"].text or "")}
    if "error" in tags:
        error = tags["error"]
        kind = _error_kind(error.get("message", ""))
        return "error", {"kind": kind, "exception": _exception_type(error.text or "")}
    if "skipped" in tags:
        return "skipped", None
    return "passed", None


def _duration(raw: str | None) -> float | None:
    try:
        return round(float(raw), 3) if raw is not None else None
    except ValueError:
        return None


def _leaf_suites(root: ET.Element) -> list[ET.Element]:
    return [s for s in root.iter("testsuite") if s.find("testsuite") is None]


def parse_report(raw: bytes | None, *, truncated: bool = False) -> Report:
    if raw is None:
        return Report(ReportStatus.MISSING, detail="no JUnit report was written")
    if truncated or len(raw) > MAX_REPORT_BYTES:
        return Report(ReportStatus.INCOMPLETE, detail="the JUnit report was too large to read")
    # audit_2 I1: only UTF-8 (pytest's own encoding). Any other encoding could hide a DTD from
    # the byte-level check below.
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return Report(ReportStatus.MALFORMED, detail="the JUnit report is not UTF-8")
    if b"\x00" in raw or _NON_UTF8_DECL.search(raw[:200]):
        return Report(ReportStatus.MALFORMED, detail="the JUnit report is not UTF-8")
    if _DTD.search(raw):
        return Report(ReportStatus.MALFORMED, detail="DTD or entity declarations are not allowed")
    try:
        root = ET.fromstring(raw)  # noqa: S314 - DTDs refused above; size capped
    except ET.ParseError as exc:
        return Report(ReportStatus.MALFORMED, detail=f"not valid XML: {exc}"[:200])
    if root.tag not in ("testsuite", "testsuites"):
        return Report(ReportStatus.MALFORMED, detail=f"unexpected root element <{root.tag}>")

    summary = dict.fromkeys(_SUMMARY_KEYS, 0)
    try:
        for suite in _leaf_suites(root):
            for key in _SUMMARY_KEYS:
                summary[key] += int(suite.get(key, "0"))
    except ValueError:
        return Report(ReportStatus.MALFORMED, detail="non-numeric test counts")

    cases = list(root.iter("testcase"))
    if len(cases) > MAX_TESTS:
        return Report(ReportStatus.INCOMPLETE, summary, detail=f"more than {MAX_TESTS} tests")

    tests: list[dict[str, Any]] = []
    canary: list[str] = []
    seen: set[str] = set()
    for case in cases:
        if _is_canary(case):
            outcome, _ = _outcome(case)
            canary.append(outcome)
            summary["tests"] -= 1
            counter = {"failed": "failures", "error": "errors", "skipped": "skipped"}.get(outcome)
            if counter:
                summary[counter] -= 1
            continue
        name = case.get("name")
        if not name:
            return Report(ReportStatus.MALFORMED, detail="a testcase has no name")
        classname = case.get("classname", "")
        outcome, failure = _outcome(case)
        node_id = node_id_for(case.get("file"), classname, name)
        if node_id is not None:
            if node_id in seen:
                return Report(ReportStatus.AMBIGUOUS, summary, detail=f"duplicate test {node_id}")
            seen.add(node_id)
        entry: dict[str, Any] = {
            "node_id": node_id,
            "outcome": outcome,
            "classname": redact(classname)[:MAX_ID_CHARS],
            "duration": _duration(case.get("time")),
        }
        if failure is not None:
            entry["failure"] = failure
            if failure["kind"] == "collection":
                entry["collection_error"] = True
        tests.append(entry)
    summary = {k: max(v, 0) for k, v in summary.items()}
    return Report(ReportStatus.OK, summary, tests, canary=canary)
