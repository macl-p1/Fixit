"""The result a sandbox runner posts back (Phase 6.3 S2), checked strictly.

The runner's host runs untrusted code, so a result is treated as untrusted input: exact keys,
exact types (a bool is not an int), size caps that match what the executor can produce,
known outcomes and statuses, and test identities that the JUnit parser could have built.
Every free-text field is redacted again here. Anything off is rejected as a whole; nothing is
"cleaned up" into something the validation policy might trust.
"""

import re
from dataclasses import asdict
from pathlib import PurePosixPath
from typing import Any

from apps.agent_service.redact import redact

from .commands import safe_node_id
from .executor import MAX_OUTPUT_CHARS, MAX_RERUN_TESTS, SandboxResult
from .junit import MAX_ID_CHARS, MAX_TESTS, ReportStatus

MAX_RESULT_BYTES = 8_000_000  # 20 000 test entries plus output fit with room to spare
MAX_OUTPUT = MAX_OUTPUT_CHARS + 100  # the executor's tail plus its "truncated" marker
MAX_ERROR = 1000
MAX_DETAIL = 500
MAX_COUNT = 1_000_000_000
INT32 = 2**31 - 1

PHASES = {"setup", "install", "test"}
OUTCOMES = {"passed", "failed", "error", "skipped"}
FAILURE_KINDS = {"call", "setup", "teardown", "error", "collection"}
REPORT_STATUSES = {""} | {s.value for s in ReportStatus}
RERUN_STATUSES = {s.value for s in ReportStatus} | {"skipped"}
CANARY_OUTCOMES = {"", "passed", "failed", "error", "skipped"}
JUNIT_KEYS = {"tests", "failures", "errors", "skipped"}
RESULT_KEYS = {
    "phase",
    "install_ok",
    "exit_code",
    "timed_out",
    "output",
    "junit",
    "report_status",
    "test_results",
    "rerun",
    "duration_ms",
    "error",
}
_EXCEPTION_NAME = re.compile(r"^[A-Za-z_][\w.]{0,99}$")


class InvalidResult(ValueError):
    pass


def result_payload(result: SandboxResult) -> dict[str, Any]:
    """What a runner posts for a SandboxResult (the executor's install list isn't sent)."""
    data = asdict(result)
    data.pop("install_commands", None)
    return data


def _fail(where: str, why: str) -> InvalidResult:
    return InvalidResult(f"{where}: {why}")


def _obj(value: Any, where: str, required: set[str], allowed: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail(where, "must be an object")
    keys = set(value)
    if keys - allowed:
        raise _fail(where, f"unknown keys {sorted(keys - allowed)[:5]}")
    if required - keys:
        raise _fail(where, f"missing keys {sorted(required - keys)[:5]}")
    return value


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise _fail(where, "must be true or false")
    return value


def _int(value: Any, where: str, lo: int, hi: int, *, nullable: bool = False) -> int | None:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _fail(where, f"must be an integer in [{lo}, {hi}]")
    return value


def _str(value: Any, where: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise _fail(where, f"must be a string of at most {limit} characters")
    return value


def _choice(value: Any, where: str, options: set[str]) -> str:
    if not isinstance(value, str) or value not in options:
        raise _fail(where, "not an allowed value")
    return value


def plausible_node_id(node_id: str) -> bool:
    """A node ID the JUnit parser could have built: a relative ``.py`` path (no ``..``, ``~``
    or leading ``-``), then ``::`` parts; no control characters; nothing redact() would change."""
    if not node_id or len(node_id) > MAX_ID_CHARS or node_id.startswith(("-", "~")):
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in node_id) or redact(node_id) != node_id:
        return False
    path = node_id.split("::", 1)[0]
    pure = PurePosixPath(path)
    return path.endswith(".py") and not pure.is_absolute() and ".." not in pure.parts


def _tests(value: Any, where: str, limit: int) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > limit:
        raise _fail(where, f"must be a list of at most {limit} tests")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for i, raw in enumerate(value):
        at = f"{where}[{i}]"
        entry = _obj(
            raw,
            at,
            {"node_id", "outcome"},
            {"node_id", "outcome", "classname", "duration", "failure", "collection_error"},
        )
        node_id = entry["node_id"]
        if node_id is not None:
            if not isinstance(node_id, str) or not plausible_node_id(node_id):
                raise _fail(at, "unsafe or invalid node_id")
            if node_id in seen:
                raise _fail(at, "duplicate node_id")
            seen.add(node_id)
        clean: dict[str, Any] = {
            "node_id": node_id,
            "outcome": _choice(entry["outcome"], f"{at}.outcome", OUTCOMES),
        }
        if "classname" in entry:
            clean["classname"] = redact(_str(entry["classname"], f"{at}.classname", MAX_ID_CHARS))
        if "duration" in entry:
            duration = entry["duration"]
            if duration is not None and (
                isinstance(duration, bool)
                or not isinstance(duration, int | float)
                or not 0 <= duration <= 10**7
            ):
                raise _fail(f"{at}.duration", "must be a non-negative number or null")
            clean["duration"] = duration
        if "failure" in entry:
            failure = _obj(
                entry["failure"], f"{at}.failure", {"kind", "exception"}, {"kind", "exception"}
            )
            exception = _str(failure["exception"], f"{at}.failure.exception", 100)
            if exception != "unknown" and (
                not _EXCEPTION_NAME.match(exception) or redact(exception) != exception
            ):
                raise _fail(f"{at}.failure.exception", "not an exception name")
            clean["failure"] = {
                "kind": _choice(failure["kind"], f"{at}.failure.kind", FAILURE_KINDS),
                "exception": exception,
            }
        if "collection_error" in entry:
            clean["collection_error"] = _bool(entry["collection_error"], f"{at}.collection_error")
        out.append(clean)
    return out


def _junit(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    data = _obj(value, "junit", JUNIT_KEYS, JUNIT_KEYS)
    return {k: int(_int(data[k], f"junit.{k}", 0, MAX_COUNT) or 0) for k in sorted(JUNIT_KEYS)}


def _rerun(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    data = _obj(
        value,
        "rerun",
        {"tests", "status"},
        {"tests", "status", "detail", "exit_code", "timed_out", "results"},
    )
    tests = data["tests"]
    if not isinstance(tests, list) or len(tests) > MAX_RERUN_TESTS:
        raise _fail("rerun.tests", f"must be a list of at most {MAX_RERUN_TESTS} node IDs")
    if not all(isinstance(t, str) and safe_node_id(t) and plausible_node_id(t) for t in tests):
        raise _fail("rerun.tests", "unsafe node ID")
    clean: dict[str, Any] = {
        "tests": list(tests),
        "status": _choice(data["status"], "rerun.status", RERUN_STATUSES),
    }
    if "detail" in data:
        clean["detail"] = redact(_str(data["detail"], "rerun.detail", MAX_DETAIL))
    if "exit_code" in data:
        clean["exit_code"] = _int(
            data["exit_code"], "rerun.exit_code", -INT32, INT32, nullable=True
        )
    if "timed_out" in data:
        clean["timed_out"] = _bool(data["timed_out"], "rerun.timed_out")
    if "results" in data:
        results = data["results"]
        clean["results"] = (
            None if results is None else _tests(results, "rerun.results", MAX_RERUN_TESTS * 10)
        )
    return clean


def parse_result(value: Any) -> SandboxResult:
    """A SandboxResult from a posted result, or InvalidResult."""
    # "canary" is optional so a runner from before audit_2 H1 is still understood; its pytest
    # results then count as inconclusive (no control test).
    data = _obj(value, "result", RESULT_KEYS, RESULT_KEYS | {"canary"})
    report_status = _choice(data["report_status"], "report_status", REPORT_STATUSES)
    tests = data["test_results"]
    test_results = None if tests is None else _tests(tests, "test_results", MAX_TESTS)
    if (report_status == ReportStatus.OK) != (test_results is not None):
        raise _fail("test_results", "present exactly when report_status is 'ok'")
    exit_code = _int(data["exit_code"], "exit_code", -INT32, INT32, nullable=True)
    return SandboxResult(
        phase=_choice(data["phase"], "phase", PHASES),
        install_ok=_bool(data["install_ok"], "install_ok"),
        exit_code=exit_code,
        timed_out=_bool(data["timed_out"], "timed_out"),
        output=redact(_str(data["output"], "output", MAX_OUTPUT)),
        junit=_junit(data["junit"]),
        report_status=report_status,
        test_results=test_results,
        rerun=_rerun(data["rerun"]),
        duration_ms=int(_int(data["duration_ms"], "duration_ms", 0, INT32) or 0),
        error=redact(_str(data["error"], "error", MAX_ERROR)),
        canary=_choice(data.get("canary", ""), "canary", CANARY_OUTCOMES),
    )
