"""CI env pass-through: plain `env:` values from the failing workflow reach the sandbox's test
step, filtered so nothing can change how Python, pip, the shell or the network behave, and no
GitHub expression (secrets, tokens, matrix) ever gets through."""

import os
from pathlib import Path

import pytest

from apps.sandbox_service.ci_env import (
    MAX_VALUE_CHARS,
    MAX_VARIABLES,
    MAX_WORKFLOW_BYTES,
    EnvRejected,
    check_env,
    ci_environment,
    ci_workdir,
)
from apps.sandbox_service.env_policy import WorkdirRejected, check_workdir

CI = """\
name: CI
on: [push]
env:
  INVOICE_CURRENCY: EUR
  DEBUG: true
  RETRIES: 3
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      DATABASE_URL: sqlite:///test.db
    steps:
      - uses: actions/checkout@v4
        env:
          STEP_ONLY: "1"
      - run: pytest -q
"""


def repo(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


def test_workflow_and_single_job_env_are_passed_as_strings(tmp_path: Path) -> None:
    root = repo(tmp_path, {".github/workflows/ci.yml": CI})
    assert ci_environment(root, "CI") == {
        "INVOICE_CURRENCY": "EUR",
        "DEBUG": "true",
        "RETRIES": "3",
        "DATABASE_URL": "sqlite:///test.db",
    }  # step-level env is not replicated


def test_job_env_overrides_workflow_env(tmp_path: Path) -> None:
    text = CI.replace("DATABASE_URL: sqlite:///test.db", "INVOICE_CURRENCY: USD")
    root = repo(tmp_path, {".github/workflows/ci.yml": text})
    assert ci_environment(root, "CI")["INVOICE_CURRENCY"] == "USD"


def test_workflow_without_a_name_matches_by_path(tmp_path: Path) -> None:
    root = repo(tmp_path, {".github/workflows/tests.yaml": CI.replace("name: CI\n", "")})
    assert ci_environment(root, ".github/workflows/tests.yaml")["INVOICE_CURRENCY"] == "EUR"
    assert ci_environment(root, "CI") == {}


def test_only_the_failing_workflow_is_used(tmp_path: Path) -> None:
    other = CI.replace("name: CI", "name: Lint").replace("EUR", "GBP")
    root = repo(tmp_path, {".github/workflows/ci.yml": CI, ".github/workflows/lint.yml": other})
    assert ci_environment(root, "CI")["INVOICE_CURRENCY"] == "EUR"
    assert ci_environment(root, "Lint")["INVOICE_CURRENCY"] == "GBP"


def test_ambiguous_or_missing_workflow_gives_nothing(tmp_path: Path) -> None:
    root = repo(tmp_path, {".github/workflows/a.yml": CI, ".github/workflows/b.yml": CI})
    assert ci_environment(root, "CI") == {}
    assert ci_environment(tmp_path / "nowhere", "CI") == {}


def test_several_jobs_use_only_workflow_level_env(tmp_path: Path) -> None:
    text = CI + "  lint:\n    runs-on: ubuntu-latest\n    env:\n      LINT: '1'\n    steps: []\n"
    root = repo(tmp_path, {".github/workflows/ci.yml": text})
    env = ci_environment(root, "CI")
    assert env == {"INVOICE_CURRENCY": "EUR", "DEBUG": "true", "RETRIES": "3"}


@pytest.mark.parametrize(
    "line",
    [
        "TOKEN: ${{ secrets.API_TOKEN }}",
        "GH: ${{ github.token }}",
        "PY: ${{ matrix.python }}",
        "MIXED: prefix-${{ secrets.X }}",
        "PATH: /evil/bin",
        "HOME: /root",
        "LD_PRELOAD: /tmp/x.so",
        "PYTHONPATH: /tmp",
        "PYTHONSTARTUP: /tmp/x.py",
        "PIP_INDEX_URL: https://evil.example",
        "UV_INDEX_URL: https://evil.example",
        "HTTPS_PROXY: http://evil:1",
        "https_proxy: http://evil:1",
        "NO_PROXY: '*'",
        "GITHUB_TOKEN: abc",
        "ACTIONS_RUNTIME_TOKEN: abc",
        "RUNNER_TEMP: /tmp",
        "BUILDFIX_RUNNER_KEY: abc",
        "SSL_CERT_FILE: /tmp/ca.pem",
        "REQUESTS_CA_BUNDLE: /tmp/ca.pem",
        "GIT_SSH_COMMAND: sh",
        "BASH_ENV: /tmp/x",
        "TMPDIR: /work",
        "VIRTUAL_ENV: /x",
        "PYTEST_ADDOPTS: -p evil",
        "PYTEST_PLUGINS: evil",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD: '1'",
        "COVERAGE_PROCESS_START: .coveragerc",
        "COV_CORE_SOURCE: src",
        "SETUPTOOLS_USE_DISTUTILS: stdlib",
        "DISTUTILS_DEBUG: '1'",
        "TOX_TESTENV_PASSENV: '*'",
        "NOX_DEFAULT_VENV_BACKEND: none",
        "HYPOTHESIS_PROFILE: ci",
        "NESTED: {a: 1}",
        "LISTED: [1, 2]",
        "EMPTY_NULL: null",
        "1BAD: x",
        "has-dash: x",
    ],
)
def test_unsafe_variables_are_dropped(tmp_path: Path, line: str) -> None:
    text = CI.replace("  RETRIES: 3\n", f"  RETRIES: 3\n  {line}\n")
    root = repo(tmp_path, {".github/workflows/ci.yml": text})
    env = ci_environment(root, "CI")
    assert set(env) == {"INVOICE_CURRENCY", "DEBUG", "RETRIES", "DATABASE_URL"}


def test_values_with_nul_or_too_long_are_dropped(tmp_path: Path) -> None:
    long = "x" * (MAX_VALUE_CHARS + 1)
    text = CI.replace("  RETRIES: 3\n", f'  RETRIES: 3\n  LONG: {long}\n  NUL: "a\\0b"\n')
    root = repo(tmp_path, {".github/workflows/ci.yml": text})
    assert "LONG" not in ci_environment(root, "CI")
    assert "NUL" not in ci_environment(root, "CI")


def test_variable_count_is_capped(tmp_path: Path) -> None:
    many = "".join(f"  V{i:03d}: x\n" for i in range(MAX_VARIABLES + 20))
    root = repo(tmp_path, {".github/workflows/ci.yml": f"name: CI\nenv:\n{many}jobs: {{}}\n"})
    assert len(ci_environment(root, "CI")) == MAX_VARIABLES


def test_yaml_aliases_are_refused(tmp_path: Path) -> None:
    bomb = (
        "name: CI\n"
        "x: &a [lol, lol, lol, lol, lol, lol, lol, lol, lol]\n"
        "y: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
        "z: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b]\n"
        "env:\n  INVOICE_CURRENCY: EUR\n"
    )
    root = repo(tmp_path, {".github/workflows/ci.yml": bomb})
    assert ci_environment(root, "CI") == {}


def test_unsafe_yaml_tags_are_refused(tmp_path: Path) -> None:
    text = "name: CI\nenv:\n  X: !!python/object/apply:os.system ['true']\n"
    root = repo(tmp_path, {".github/workflows/ci.yml": text})
    assert ci_environment(root, "CI") == {}


def test_oversize_malformed_and_symlinked_workflows_are_skipped(tmp_path: Path) -> None:
    big = CI + "#" * MAX_WORKFLOW_BYTES
    root = repo(
        tmp_path,
        {".github/workflows/big.yml": big, ".github/workflows/bad.yml": "name: CI\nenv: [\n"},
    )
    assert ci_environment(root, "CI") == {}
    outside = tmp_path / "outside.yml"
    outside.write_text(CI)
    (root / ".github/workflows/big.yml").unlink()
    (root / ".github/workflows/bad.yml").unlink()
    os.symlink(outside, root / ".github/workflows/link.yml")
    assert ci_environment(root, "CI") == {}


# -- strict check (runner and executor side) ---------------------------------------------------


def test_check_env_accepts_what_ci_environment_produces(tmp_path: Path) -> None:
    root = repo(tmp_path, {".github/workflows/ci.yml": CI})
    env = ci_environment(root, "CI")
    assert check_env(env) == env
    assert check_env({}) == {}


@pytest.mark.parametrize(
    "env",
    [
        [],
        "X=1",
        {"PATH": "/x"},
        {"LD_PRELOAD": "x"},
        {"https_proxy": "http://x"},
        {"GITHUB_TOKEN": "x"},
        {"PYTEST_ADDOPTS": "-p evil"},
        {"PYTEST_PLUGINS": "evil"},
        {"pytest_addopts": "-x"},
        {"X": 1},
        {"X": "${{ secrets.Y }}"},
        {"X": "a\x00b"},
        {"X": "x" * (MAX_VALUE_CHARS + 1)},
        {"bad-name": "x"},
        {f"V{i}": "x" for i in range(MAX_VARIABLES + 1)},
    ],
)
def test_check_env_rejects_anything_unsafe(env: object) -> None:
    with pytest.raises(EnvRejected):
        check_env(env)


# -- the failing step's working-directory (field test S10) ---------------------------------------

STEP_DIR = """\
name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pip install -e .
      - run: python -m pytest -q test_pkg
        working-directory: tests
"""


def test_the_failing_steps_working_directory_is_found(tmp_path: Path) -> None:
    root = repo(tmp_path, {".github/workflows/ci.yml": STEP_DIR, "tests/test_pkg/t.py": ""})
    assert ci_workdir(root, "CI", "python -m pytest -q test_pkg") == "tests"
    assert ci_workdir(root, "CI", "pip install -e .") == ""  # that step has none


def test_a_multi_line_run_is_matched_by_its_first_line(tmp_path: Path) -> None:
    text = STEP_DIR.replace(
        "      - run: python -m pytest -q test_pkg\n",
        "      - run: |\n          python -m pytest -q test_pkg\n          echo done\n",
    )
    root = repo(tmp_path, {".github/workflows/ci.yml": text, "tests/x.py": ""})
    assert ci_workdir(root, "CI", "python -m pytest -q test_pkg") == "tests"


def test_job_and_workflow_defaults_apply_and_the_step_wins(tmp_path: Path) -> None:
    text = (
        "name: CI\non: push\ndefaults:\n  run:\n    working-directory: pkg\n"
        "jobs:\n  test:\n    runs-on: x\n    steps:\n      - run: pytest -q\n"
    )
    root = repo(tmp_path, {".github/workflows/ci.yml": text, "pkg/a.py": "", "job/a.py": ""})
    assert ci_workdir(root, "CI", "pytest -q") == "pkg"
    job = text.replace(
        "    runs-on: x\n",
        "    runs-on: x\n    defaults:\n      run:\n        working-directory: job\n",
    )
    (root / ".github/workflows/ci.yml").write_text(job)
    assert ci_workdir(root, "CI", "pytest -q") == "job"
    step = job.replace(
        "      - run: pytest -q\n", "      - run: pytest -q\n        working-directory: ./pkg/\n"
    )
    (root / ".github/workflows/ci.yml").write_text(step)
    assert ci_workdir(root, "CI", "pytest -q") == "pkg"


@pytest.mark.parametrize(
    "value",
    ["../outside", "/etc", "tests/../../x", "${{ matrix.dir }}", "tests;rm -rf /", "missing", "."],
)
def test_unsafe_missing_or_root_working_directories_give_none(tmp_path: Path, value: str) -> None:
    text = STEP_DIR.replace("working-directory: tests", f"working-directory: '{value}'")
    root = repo(tmp_path, {".github/workflows/ci.yml": text, "tests/x.py": ""})
    assert ci_workdir(root, "CI", "python -m pytest -q test_pkg") == ""


def test_a_symlinked_working_directory_gives_none(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = repo(tmp_path / "repo", {".github/workflows/ci.yml": STEP_DIR})
    (root / "tests").symlink_to(outside)
    assert ci_workdir(root, "CI", "python -m pytest -q test_pkg") == ""


def test_ambiguous_steps_or_no_command_give_none(tmp_path: Path) -> None:
    text = (
        STEP_DIR + "      - run: python -m pytest -q test_pkg\n        working-directory: other\n"
    )
    root = repo(tmp_path, {".github/workflows/ci.yml": text, "tests/x.py": "", "other/x.py": ""})
    assert ci_workdir(root, "CI", "python -m pytest -q test_pkg") == ""
    assert ci_workdir(root, "CI", None) == ""
    assert ci_workdir(root, "Other", "python -m pytest -q test_pkg") == ""


@pytest.mark.parametrize("value", ["", "tests", "src/pkg-1/tests_2.d"])
def test_check_workdir_accepts_plain_relative_paths(value: str) -> None:
    assert check_workdir(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "/abs",
        "..",
        "a/../b",
        "./a",
        "a/",
        "a//b",
        "a b",
        "a;b",
        "${{ x }}",
        "a\\b",
        "x" * 201,
        5,
        None,
    ],
)
def test_check_workdir_rejects_anything_else(value: object) -> None:
    with pytest.raises(WorkdirRejected):
        check_workdir(value)
