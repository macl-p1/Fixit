"""Which check runs in the sandbox (SPEC §3.6).

The failed CI step's command is reused only when it is an allowlisted check command with
plain arguments. It always runs as an argument list (never through a shell). Anything else
falls back to ``python -m pytest -q``.
"""

import shlex

DEFAULT_CHECK = ["python", "-m", "pytest", "-q"]
JUNIT_PATH = "/tmp/junit.xml"  # noqa: S108 - inside the sandbox container's private tmpfs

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


def _is_pytest(argv: list[str]) -> bool:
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
    reporting = {"-p", "no:cacheprovider", f"--junitxml={JUNIT_PATH}"}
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
    if _is_pytest(argv):
        return [*argv, "-p", "no:cacheprovider", f"--junitxml={JUNIT_PATH}"]
    return list(argv)
