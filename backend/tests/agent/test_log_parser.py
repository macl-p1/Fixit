"""Deterministic GitHub Actions log parsing (PLAN Phase 2)."""

from apps.agent_service.log_parser import parse_job_log

PYTEST_LOG = """\
2024-05-01T10:00:00.0000000Z ##[group]Run actions/checkout@v4
2024-05-01T10:00:01.0000000Z Syncing repository: acme/shop
2024-05-01T10:00:02.0000000Z ##[endgroup]
2024-05-01T10:00:03.0000000Z ##[group]Run pip install -r requirements.txt
2024-05-01T10:00:04.0000000Z Successfully installed requests-2.31.0
2024-05-01T10:00:05.0000000Z ##[endgroup]
2024-05-01T10:00:06.0000000Z ##[group]Run pytest -q
2024-05-01T10:00:06.1000000Z \x1b[36;1mpytest -q\x1b[0m
2024-05-01T10:00:06.2000000Z shell: /usr/bin/bash -e {0}
2024-05-01T10:00:06.3000000Z ##[endgroup]
2024-05-01T10:00:07.0000000Z ============================= test session starts ==============================
2024-05-01T10:00:07.1000000Z collected 3 items
2024-05-01T10:00:07.2000000Z
2024-05-01T10:00:07.3000000Z tests/test_cart.py .F.                                                     [100%]
2024-05-01T10:00:07.4000000Z
2024-05-01T10:00:07.5000000Z =================================== FAILURES ===================================
2024-05-01T10:00:07.6000000Z ________________________________ test_total _________________________________
2024-05-01T10:00:07.7000000Z
2024-05-01T10:00:07.8000000Z     def test_total():
2024-05-01T10:00:07.9000000Z >       assert cart_total([1, 2]) == 3
2024-05-01T10:00:08.0000000Z E       assert 4 == 3
2024-05-01T10:00:08.1000000Z
2024-05-01T10:00:08.2000000Z /home/runner/work/shop/shop/tests/test_cart.py:8: AssertionError
2024-05-01T10:00:08.3000000Z   File "/home/runner/work/shop/shop/src/shop/cart.py", line 4, in cart_total
2024-05-01T10:00:08.4000000Z   File "/opt/hostedtoolcache/Python/3.12.1/x64/lib/python3.12/site-packages/x.py", line 1, in y
2024-05-01T10:00:08.5000000Z =========================== short test summary info ============================
2024-05-01T10:00:08.6000000Z FAILED tests/test_cart.py::test_total - assert 4 == 3
2024-05-01T10:00:08.7000000Z ========================= 1 failed, 2 passed in 0.05s ==========================
2024-05-01T10:00:08.8000000Z ##[error]Process completed with exit code 1.
2024-05-01T10:00:09.0000000Z ##[group]Run actions/upload-artifact@v4
2024-05-01T10:00:09.1000000Z ##[endgroup]
"""


def test_finds_failed_step_and_command() -> None:
    parsed = parse_job_log(PYTEST_LOG)
    assert parsed.failed_step == "Run pytest -q"
    assert parsed.command == "pytest -q"


def test_strips_timestamps_and_ansi() -> None:
    parsed = parse_job_log(PYTEST_LOG)
    assert "2024-05-01T" not in parsed.excerpt
    assert "\x1b[" not in parsed.excerpt
    assert "E       assert 4 == 3" in parsed.excerpt


def test_extracts_failing_tests_and_repo_files() -> None:
    parsed = parse_job_log(PYTEST_LOG)
    assert parsed.failing_tests == ["tests/test_cart.py::test_total"]
    # Runner prefix stripped; site-packages excluded; order of first appearance.
    assert parsed.file_paths == ["tests/test_cart.py", "src/shop/cart.py"]


def test_error_lines() -> None:
    parsed = parse_job_log(PYTEST_LOG)
    assert "E       assert 4 == 3" in parsed.error_lines
    assert "##[error]Process completed with exit code 1." in parsed.error_lines
    assert any(
        line.startswith("FAILED tests/test_cart.py::test_total") for line in parsed.error_lines
    )


def test_import_error_traceback() -> None:
    log = (
        "##[group]Run python -m pytest\n"
        "##[endgroup]\n"
        "ImportError while importing test module '/home/runner/work/app/app/tests/test_api.py'.\n"
        "Traceback:\n"
        "tests/test_api.py:3: in <module>\n"
        "    from app.client import fetch\n"
        "E   ModuleNotFoundError: No module named 'app.client'\n"
        "ERROR tests/test_api.py\n"
        "##[error]Process completed with exit code 2.\n"
    )
    parsed = parse_job_log(log)
    assert parsed.command == "python -m pytest"
    assert parsed.file_paths == ["tests/test_api.py"]
    assert "E   ModuleNotFoundError: No module named 'app.client'" in parsed.error_lines


def test_ruff_output() -> None:
    log = (
        "##[group]Run ruff check .\n"
        "##[endgroup]\n"
        "src/pkg/util.py:1:8: F401 [*] `os` imported but unused\n"
        "Found 1 error.\n"
        "##[error]Process completed with exit code 1.\n"
    )
    parsed = parse_job_log(log)
    assert parsed.command == "ruff check ."
    assert parsed.file_paths == ["src/pkg/util.py"]
    assert parsed.error_lines[0].startswith("src/pkg/util.py:1:8: F401")


def test_excerpt_is_bounded_and_keeps_the_errors() -> None:
    noise = "".join(f"line {i} of build noise\n" for i in range(50_000))
    log = noise + "E   SyntaxError: invalid syntax\n##[error]Process completed with exit code 1.\n"
    parsed = parse_job_log(log, max_excerpt_chars=5_000)
    assert len(parsed.excerpt) <= 5_000
    assert "SyntaxError: invalid syntax" in parsed.excerpt


def test_log_without_markers_falls_back_to_tail() -> None:
    log = "".join(f"line {i}\n" for i in range(1000))
    parsed = parse_job_log(log, max_excerpt_chars=200)
    assert parsed.failed_step is None and parsed.command is None
    assert "line 999" in parsed.excerpt
    assert len(parsed.excerpt) <= 200


def test_ignores_paths_outside_the_repo() -> None:
    log = (
        'File "/usr/lib/python3.12/json/decoder.py", line 3\n'
        'File "/etc/passwd", line 1\n'
        'File "../../outside.py", line 1\n'
        'File "/home/runner/work/r/r/pkg/ok.py", line 9\n'
    )
    assert parse_job_log(log).file_paths == ["pkg/ok.py"]


COLLECTION_LOG = """\
2024-05-01T10:00:06.0000000Z ##[group]Run pytest -q
2024-05-01T10:00:06.3000000Z ##[endgroup]
2024-05-01T10:00:07.0000000Z ==================================== ERRORS ====================================
2024-05-01T10:00:07.1000000Z _____________________ ERROR collecting tests/test_cart.py ______________________
2024-05-01T10:00:07.2000000Z E   ModuleNotFoundError: No module named 'shop.carts'
2024-05-01T10:00:07.3000000Z =========================== short test summary info ============================
2024-05-01T10:00:07.4000000Z ERROR tests/test_cart.py - ModuleNotFoundError: No module named 'shop.carts'
2024-05-01T10:00:07.5000000Z ERROR tests/test_api.py::test_setup - RuntimeError: db
2024-05-01T10:00:07.6000000Z !!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!!
2024-05-01T10:00:07.8000000Z ##[error]Process completed with exit code 2.
"""


def test_module_level_collection_errors_are_failing_tests_and_marked() -> None:
    parsed = parse_job_log(COLLECTION_LOG)
    assert parsed.failing_tests == ["tests/test_cart.py", "tests/test_api.py::test_setup"]
    assert parsed.collection_errors == ["tests/test_cart.py"]


def test_progress_lines_are_not_summary_lines() -> None:
    log = "[gw0] [ 50%] FAILED tests/test_cart.py::test_total\nERROR collecting tests/x.py\n"
    parsed = parse_job_log(log)
    assert parsed.failing_tests == [] and parsed.collection_errors == []


def test_subtest_failures_name_their_parent_test() -> None:
    """Field test 2026-12-22 (python-slugify): with subtests pytest prints
    "SUBFAILED(params) path::Class::test - msg"; the parent test is the failing test."""
    log = (
        "2026-12-22T06:05:34.8Z \x1b[31mSUBFAILED(replacement='--one--two', separator='-', "
        "limit=8, save_order=False)\x1b[0m tests/test_modern_word_boundary.py::\x1b[1m"
        "ModernWordBoundaryTests::test_replacement_delimiters_are_budgeted_and_preserved"
        "\x1b[0m - AssertionError: 'one-two' != '--one'\n"
        "2026-12-22T06:05:34.8Z SUBFAILED(x=1) tests/test_modern_word_boundary.py::"
        "ModernWordBoundaryTests::test_replacement_delimiters_are_budgeted_and_preserved"
        " - AssertionError\n"
        "2026-12-22T06:05:34.9Z FAILED tests/test_other.py::test_x - assert 1 == 2\n"
    )
    parsed = parse_job_log(log)
    assert parsed.failing_tests == [
        "tests/test_modern_word_boundary.py::ModernWordBoundaryTests::"
        "test_replacement_delimiters_are_budgeted_and_preserved",
        "tests/test_other.py::test_x",
    ]
