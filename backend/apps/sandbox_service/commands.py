"""Which check runs in the sandbox (SPEC §3.6).

The failed CI step's command is reused only when it is an allowlisted check command with
plain arguments. It always runs as an argument list (never through a shell). Anything else
falls back to ``python -m pytest -q``.
"""

import re
import shlex
from pathlib import PurePosixPath

DEFAULT_CHECK = ["python", "-m", "pytest", "-q"]
JUNIT_PATH = "/tmp/junit.xml"  # noqa: S108 - inside the sandbox container's private tmpfs
RERUN_JUNIT_PATH = "/tmp/junit-rerun.xml"  # noqa: S108 - same private tmpfs
# xunit1 adds each test's ``file``, which is needed to rebuild exact pytest node IDs.
# buildfix_canary (in the sandbox image) adds BuildFix's control test to the run (audit_2 H1).
_JUNIT_OPTIONS = ("-p", "no:cacheprovider", "-p", "buildfix_canary", "-o", "junit_family=xunit1")
_RERUN_PREFIX = ["python", "-P", "-m", "pytest", "-q"]
_NODE_ID = re.compile(r"^(?:[\w.-]+/)*[\w.-]+\.py(?:::[^\x00-\x1f\x7f]+)?$")
MAX_NODE_ID_CHARS = 500

_ALLOWED_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("pytest",),
    ("python", "-m", "pytest"),
    ("python3", "-m", "pytest"),
    ("ruff", "check"),
    ("ruff", "format", "--check"),
    ("flake8",),
    ("python", "-m", "flake8"),
    ("mypy",),
    ("python", "-m", "mypy"),
)
_FORBIDDEN_CHARS = set(";&|$`<>\n\r\\")


def _token_ok(token: str) -> bool:
    return (
        bool(token)
        and not token.startswith(("/", "~"))
        and ".." not in token.split("/")
        and not (set(token) & _FORBIDDEN_CHARS)
    )


def is_pytest(argv: list[str]) -> bool:
    if argv[:1] == ["pytest"]:
        return True
    rest = argv[1:]
    if rest[:1] == ["-P"]:
        rest = rest[1:]
    return rest[:2] == ["-m", "pytest"]


# Python tools that import the repo or its dependencies. ruff is a native binary and is left as is.
_BARE_TOOLS = {"pytest", "flake8", "mypy"}


def in_venv(argv: list[str]) -> list[str]:
    """Run a bare tool command as ``python -P -m <tool>`` so it uses the venv's interpreter.

    The image already ships these tools, so pip doesn't put their scripts in ``/deps/venv/bin``
    and a bare ``pytest`` would run the image's copy, which can't import the repo's installed
    dependencies. ``-P`` keeps the working directory off ``sys.path``, as with the bare script.
    """
    if argv[:1] and argv[0] in _BARE_TOOLS:
        return ["python", "-P", "-m", *argv]
    return list(argv)


def is_allowed(argv: list[str]) -> bool:
    """Second check, run by the executor right before anything is executed."""
    if not argv or not any(tuple(argv[: len(p)]) == p for p in _ALLOWED_PREFIXES):
        return False
    reporting = {*_JUNIT_OPTIONS, f"--junitxml={JUNIT_PATH}"}
    return all(token in reporting or _token_ok(token) for token in argv)


def check_command(raw: str | None) -> list[str]:
    if not raw or set(raw) & _FORBIDDEN_CHARS:
        return list(DEFAULT_CHECK)
    try:
        argv = shlex.split(raw)
    except ValueError:
        return list(DEFAULT_CHECK)
    return argv if is_allowed(argv) else list(DEFAULT_CHECK)


def with_reporting(argv: list[str]) -> list[str]:
    if is_pytest(argv):
        return [*argv, *_JUNIT_OPTIONS, f"--junitxml={JUNIT_PATH}"]
    return list(argv)


def safe_node_id(node_id: str) -> bool:
    """A pytest node ID that is safe to pass to pytest as a positional argument: a relative
    ``.py`` path (no ``..``, no leading ``-`` or ``/``), optionally followed by ``::`` parts."""
    if not node_id or node_id.startswith("-") or len(node_id) > MAX_NODE_ID_CHARS:
        return False
    if not _NODE_ID.match(node_id):
        return False
    return ".." not in PurePosixPath(node_id.split("::", 1)[0]).parts


# Options from the CI command that shape pytest's configuration, carried into the isolated
# re-run so it behaves like the full run. Test selection (paths, -k, -m, -x, ...) is not.
_CONFIG_OPTIONS = {"-c", "--config-file", "--rootdir", "-p", "-o", "--import-mode"}


def _config_options(check: list[str]) -> list[str]:
    carried: list[str] = []
    i = 0
    while i < len(check):
        token = check[i]
        name, eq, _ = token.partition("=")
        if eq and name in _CONFIG_OPTIONS and name.startswith("--"):
            carried.append(token)
        elif token in _CONFIG_OPTIONS and i + 1 < len(check):
            carried += [token, check[i + 1]]
            i += 1
        i += 1
    return carried


def rerun_command(node_ids: list[str], *, check: list[str] | None = None) -> list[str]:
    """Run only these tests again, once, with their own JUnit report (flaky-test check), using
    the same configuration options as the CI command."""
    if not node_ids or not all(safe_node_id(n) for n in node_ids):
        raise ValueError("refusing to re-run tests with unsafe node IDs")
    return [
        *_RERUN_PREFIX,
        *_config_options(check or []),
        *_JUNIT_OPTIONS,
        f"--junitxml={RERUN_JUNIT_PATH}",
        *node_ids,
    ]


def is_allowed_rerun(argv: list[str]) -> bool:
    """The executor's second check for a re-run command."""
    if argv[: len(_RERUN_PREFIX)] != _RERUN_PREFIX:
        return False
    tail = [*_JUNIT_OPTIONS, f"--junitxml={RERUN_JUNIT_PATH}"]
    rest = argv[len(_RERUN_PREFIX) :]
    i = 0
    while rest[i : i + len(tail)] != tail:  # carried configuration options
        if i >= len(rest):
            return False
        name, eq, value = rest[i].partition("=")
        if eq and name in _CONFIG_OPTIONS and name.startswith("--") and _token_ok(value):
            i += 1
        elif rest[i] in _CONFIG_OPTIONS and i + 1 < len(rest) and _token_ok(rest[i + 1]):
            i += 2
        else:
            return False
    ids = rest[i + len(tail) :]
    return bool(ids) and all(safe_node_id(n) for n in ids)
