"""Which environment variables may reach a sandbox's test step (SPEC §3.6, CI env
pass-through). Standard library only: the sandbox-runner and the executor apply ``check_env``
to every job, whatever the app side sent."""

from __future__ import annotations

import re
from typing import Any

MAX_VARIABLES = 50
MAX_VALUE_CHARS = 4096

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_DENIED_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "PWD",
        "OLDPWD",
        "IFS",
        "ENV",
        "BASH_ENV",
        "CDPATH",
        "TMPDIR",
        "TMP",
        "TEMP",
        "VIRTUAL_ENV",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_OPTIONS",
        "PERL5OPT",
        "RUBYOPT",
        "JAVA_TOOL_OPTIONS",
    }
)
_DENIED_PREFIXES = (
    "LD_",
    "DYLD_",
    "PYTHON",
    "PIP_",
    "UV_",
    "CONDA",
    "GIT_",
    "SSL_",
    "GITHUB_",
    "ACTIONS_",
    "RUNNER_",
    "BUILDFIX_",
    "BASH_FUNC_",
    "DOCKER_",
    # Test tooling: these change which tests run, which plugins load, or how results come out.
    "PYTEST_",
    "COV",
    "SETUPTOOLS_",
    "DISTUTILS_",
    "TOX_",
    "NOX_",
    "HYPOTHESIS_",
)


class EnvRejected(ValueError):
    """A job environment that isn't safe to hand to the sandbox."""


def name_ok(name: str) -> bool:
    if not _NAME.fullmatch(name):
        return False
    upper = name.upper()
    if upper in _DENIED_NAMES or upper.startswith(_DENIED_PREFIXES):
        return False
    return not upper.endswith("_PROXY")  # HTTP(S)_PROXY, ALL_PROXY, NO_PROXY, any case


def value_ok(value: str) -> bool:
    return len(value) <= MAX_VALUE_CHARS and "\x00" not in value and "${{" not in value


def check_env(env: Any) -> dict[str, str]:
    """Strict: every name and value must be safe, or the whole environment is refused."""
    if not isinstance(env, dict):
        raise EnvRejected("environment is not a mapping")
    if len(env) > MAX_VARIABLES:
        raise EnvRejected(f"more than {MAX_VARIABLES} variables")
    for name, value in env.items():
        if not isinstance(name, str) or not name_ok(name):
            raise EnvRejected(f"variable name not allowed: {str(name)[:64]!r}")
        if not isinstance(value, str) or not value_ok(value):
            raise EnvRejected(f"value not allowed for {name}")
    return dict(env)
