"""Per-test JUnit parsing (real pytest xunit1 reports, saved under tests/sandbox/junit/)."""

from pathlib import Path

import pytest

from apps.sandbox_service.junit import ReportStatus, node_id_for, parse_report

SAMPLES = Path(__file__).parent / "junit"


def sample(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


def by_id(report: object) -> dict[str, dict[str, object]]:
    return {t["node_id"]: t for t in report.tests}  # type: ignore[attr-defined]


def test_real_report_gives_one_result_per_test() -> None:
    report = parse_report(sample("xunit1.xml"))
    assert report.status == ReportStatus.OK
    assert report.summary == {"tests": 9, "failures": 2, "errors": 1, "skipped": 2}
    results = by_id(report)
    assert {k: v["outcome"] for k, v in results.items()} == {
        "tests/sub/test_b.py::test_b": "passed",
        "tests/test_a.py::test_pass": "passed",
        "tests/test_a.py::test_fail": "failed",
        "tests/test_a.py::test_param[1]": "passed",
        "tests/test_a.py::test_param[2]": "failed",
        "tests/test_a.py::test_skip": "skipped",
        "tests/test_a.py::test_xfail": "skipped",
        "tests/test_a.py::TestK::test_m": "passed",
        "tests/test_a.py::test_err": "error",
    }
    fail = results["tests/test_a.py::test_fail"]
    assert fail["classname"] == "tests.test_a" and fail["duration"] == 0.001
    assert set(fail) == {"node_id", "outcome", "classname", "duration", "failure"}
    assert fail["failure"] == {"kind": "call", "exception": "AssertionError"}  # no message
    assert "failure" not in results["tests/test_a.py::test_pass"]
    assert results["tests/test_a.py::test_err"]["failure"] == {
        "kind": "setup",
        "exception": "RuntimeError",
    }


def test_collection_error_is_flagged() -> None:
    report = parse_report(sample("xunit1_collect.xml"))
    assert report.status == ReportStatus.OK
    (only,) = report.tests
    assert only["node_id"] == "tests/test_broken.py"
    assert only["outcome"] == "error" and only["collection_error"] is True
    assert only["failure"] == {"kind": "collection", "exception": "ModuleNotFoundError"}


def test_missing_report_is_not_an_empty_suite() -> None:
    report = parse_report(None)
    assert report.status == ReportStatus.MISSING
    assert report.tests is None and report.summary is None


@pytest.mark.parametrize(
    "raw",
    [
        b"<not xml",
        b"<html><body>hi</body></html>",
        b'<testsuite tests="x"><testcase classname="a" name="b" file="a.py"/></testsuite>',
        b"<testsuites><testsuite><testcase/></testsuite></testsuites>",  # testcase without a name
    ],
)
def test_malformed_reports(raw: bytes) -> None:
    report = parse_report(raw)
    assert report.status == ReportStatus.MALFORMED
    assert report.tests is None


def test_truncated_report_is_incomplete() -> None:
    report = parse_report(sample("xunit1.xml"), truncated=True)
    assert report.status == ReportStatus.INCOMPLETE and report.tests is None


def test_dtds_and_entities_are_refused() -> None:
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]>'
        b'<testsuite tests="1"><testcase classname="t" name="&b;" file="t.py"/></testsuite>'
    )
    report = parse_report(bomb)
    assert report.status == ReportStatus.MALFORMED and "DTD" in report.detail


def test_duplicate_test_identities_are_ambiguous() -> None:
    raw = (
        b'<testsuite tests="2" failures="1" errors="0" skipped="0">'
        b'<testcase classname="tests.test_a" name="test_x" file="tests/test_a.py"/>'
        b'<testcase classname="tests.test_a" name="test_x" file="tests/test_a.py">'
        b'<failure message="x"/></testcase></testsuite>'
    )
    assert parse_report(raw).status == ReportStatus.AMBIGUOUS


def test_nested_suites_are_summed_once() -> None:
    raw = (
        b"<testsuites>"
        b'<testsuite tests="1" failures="1" errors="0" skipped="0">'
        b'<testcase classname="tests.test_a" name="t1" file="tests/test_a.py">'
        b'<failure message="m"/></testcase></testsuite>'
        b'<testsuite tests="2" failures="0" errors="0" skipped="1">'
        b'<testsuite tests="2" failures="0" errors="0" skipped="1">'
        b'<testcase classname="tests.test_b" name="t2" file="tests/test_b.py"/>'
        b'<testcase classname="tests.test_b" name="t3" file="tests/test_b.py"><skipped/></testcase>'
        b"</testsuite></testsuite></testsuites>"
    )
    report = parse_report(raw)
    assert report.status == ReportStatus.OK
    assert report.summary == {"tests": 3, "failures": 1, "errors": 0, "skipped": 1}
    assert [t["outcome"] for t in report.tests or []] == ["failed", "passed", "skipped"]


def test_failure_and_teardown_error_on_one_test_counts_as_failed() -> None:
    raw = (
        b'<testsuite tests="1" failures="1" errors="1" skipped="0">'
        b'<testcase classname="t" name="test_x" file="t.py">'
        b'<failure message="a"/><error message="teardown"/></testcase></testsuite>'
    )
    (only,) = parse_report(raw).tests or []
    assert only["outcome"] == "failed"


@pytest.mark.parametrize(
    ("file", "classname", "name", "expected"),
    [
        ("tests/test_a.py", "tests.test_a", "test_x", "tests/test_a.py::test_x"),
        ("tests/test_a.py", "tests.test_a.TestK", "test_m", "tests/test_a.py::TestK::test_m"),
        ("tests/test_a.py", "tests.test_a.TestK.Inner", "t", "tests/test_a.py::TestK::Inner::t"),
        ("tests/test_a.py", "tests.test_a", "test_p[a.b::c]", "tests/test_a.py::test_p[a.b::c]"),
        ("tests/test_broken.py", "", "tests.test_broken", "tests/test_broken.py"),
        ("test_top.py", "test_top", "test_x", "test_top.py::test_x"),
        # classname doesn't line up with the file (inherited test, junit prefix): no identity
        ("tests/test_a.py", "other.module", "test_x", None),
        ("tests/test_a.py", "prefix.tests.test_a", "test_x", None),
        (None, "tests.test_a", "test_x", None),
        ("/abs/tests/test_a.py", "abs.tests.test_a", "test_x", None),
        ("../up/test_a.py", "up.test_a", "test_x", None),
    ],
)
def test_node_id_reconstruction(
    file: str | None, classname: str, name: str, expected: str | None
) -> None:
    assert node_id_for(file, classname, name) == expected


def test_failing_test_without_identity_is_kept_with_no_node_id() -> None:
    raw = (
        b'<testsuite tests="1" failures="1" errors="0" skipped="0">'
        b'<testcase classname="tests.test_a" name="test_x"><failure message="m"/></testcase>'
        b"</testsuite>"
    )
    report = parse_report(raw)
    assert report.status == ReportStatus.OK
    assert report.tests == [
        {
            "node_id": None,
            "outcome": "failed",
            "classname": "tests.test_a",
            "duration": None,
            "failure": {"kind": "call", "exception": "unknown"},
        }
    ]


def test_identities_that_look_like_secrets_are_dropped() -> None:
    token = "ghp_" + "A" * 36
    raw = (
        b'<testsuite tests="1" failures="1" errors="0" skipped="0">'
        b'<testcase classname="tests.test_a" name="test_x[' + token.encode() + b']" '
        b'file="tests/test_a.py"><failure message="m"/></testcase></testsuite>'
    )
    (only,) = parse_report(raw).tests or []
    assert only["node_id"] is None
    assert token not in str(only)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("x\n\ntests/test_a.py:7: TypeError", "TypeError"),
        ("E   requests.exceptions.ConnectionError: boom", "requests.exceptions.ConnectionError"),
        ("no exception line here", "unknown"),
        ("tests/t.py:1: ghp_" + "A" * 36, "unknown"),  # looks like a secret: not kept
        ("tests/t.py:1: " + "E" * 200, "unknown"),  # too long
    ],
)
def test_failure_fingerprint_keeps_only_the_exception_type(body: str, expected: str) -> None:
    raw = (
        '<testsuite tests="1" failures="1" errors="0" skipped="0">'
        '<testcase classname="t" name="test_x" file="t.py">'
        f'<failure message="secret message">{body}</failure></testcase></testsuite>'
    ).encode()
    (only,) = parse_report(raw).tests or []
    assert only["failure"] == {"kind": "call", "exception": expected}
    assert "secret message" not in str(only)


def test_teardown_error_kind() -> None:
    raw = (
        b'<testsuite tests="1" failures="0" errors="1" skipped="0">'
        b'<testcase classname="t" name="test_x" file="t.py">'
        b'<error message="failed on teardown with &quot;OSError&quot;">t.py:3: OSError</error>'
        b"</testcase></testsuite>"
    )
    (only,) = parse_report(raw).tests or []
    assert only["failure"] == {"kind": "teardown", "exception": "OSError"}
