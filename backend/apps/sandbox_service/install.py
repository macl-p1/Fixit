"""How dependencies are installed in the sandbox venv (SPEC §3.6).

Requirement files first. Then a packaged project (``[project]`` in pyproject.toml, or
setup.py) is installed editable, with its ``test`` extra when it declares one, and with its test
dependency group (PEP 735 ``[dependency-groups]`` named ``tests``, ``test`` or ``testing``) when it
has one. ``pip install --group`` needs pip 25.1, so pip is upgraded in the venv first (from PyPI,
through the sandbox's PyPI-only proxy like every other install).
"""

import tomllib
from pathlib import Path

VENV = ["python", "-m", "venv", "--system-site-packages", "/deps/venv"]
PIP = ["/deps/venv/bin/pip", "install", "--no-input"]
PIP_UPGRADE = [*PIP, "pip>=25.1"]  # pip learned --group in 25.1
TEST_GROUPS = ("tests", "test", "testing")


def _pyproject(root: Path) -> dict[str, object]:
    path = root / "pyproject.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}


def install_commands(root: Path) -> list[list[str]]:
    commands = [list(VENV)]
    # Requirement files first; the project itself is still installed after them (field test
    # S11: requirements-dev.txt often holds only the test tools, and a src/ package that isn't
    # installed can't be imported by any test).
    requirements = sorted(p.name for p in root.glob("requirements*.txt") if p.is_file())
    commands += [[*PIP, "-r", name] for name in requirements]
    data = _pyproject(root)
    project = data.get("project")
    groups = data.get("dependency-groups")
    group = next((g for g in TEST_GROUPS if isinstance(groups, dict) and g in groups), None)
    if group is not None:
        commands.append(list(PIP_UPGRADE))
    with_group = ["--group", group] if group is not None else []
    if isinstance(project, dict):
        extras = project.get("optional-dependencies") or {}
        target = ".[test]" if isinstance(extras, dict) and "test" in extras else "."
        commands.append([*PIP, *with_group, "-e", target])
    elif (root / "setup.py").is_file():
        commands.append([*PIP, *with_group, "-e", "."])
    elif group is not None:
        commands.append([*PIP, *with_group])
    return commands


def is_allowed_install(command: list[str]) -> bool:
    """Executor-side check: only the venv command, the pip upgrade, ``pip install -r/-e
    <relative path>``, and those with ``--group <tests|test|testing>`` in front (or alone)."""
    if command in (VENV, PIP_UPGRADE):
        return True
    if command[: len(PIP)] != PIP:
        return False
    rest = command[len(PIP) :]
    if rest[:1] == ["--group"]:
        if len(rest) < 2 or rest[1] not in TEST_GROUPS:
            return False
        rest = rest[2:]
        if not rest:
            return True
        if rest[:1] != ["-e"]:
            return False
    if len(rest) != 2:
        return False
    flag, target = rest
    safe = (
        bool(target)
        and not target.startswith(("/", "~", "-"))
        and ".." not in target.split("/")
        and not (set(target) & set(";&|$`<>\n\r\\ "))
    )
    return flag in ("-r", "-e") and safe
