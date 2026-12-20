"""How dependencies are installed in the sandbox venv (SPEC §3.6).

Requirement files win. Without them, a packaged project (``[project]`` in pyproject.toml, or
setup.py) is installed editable, with its ``test`` extra when it declares one.
"""

import tomllib
from pathlib import Path

VENV = ["python", "-m", "venv", "--system-site-packages", "/deps/venv"]
PIP = ["/deps/venv/bin/pip", "install", "--no-input"]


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
    requirements = sorted(p.name for p in root.glob("requirements*.txt") if p.is_file())
    if requirements:
        commands += [[*PIP, "-r", name] for name in requirements]
        return commands
    project = _pyproject(root).get("project")
    if isinstance(project, dict):
        extras = project.get("optional-dependencies") or {}
        target = ".[test]" if isinstance(extras, dict) and "test" in extras else "."
        commands.append([*PIP, "-e", target])
    elif (root / "setup.py").is_file():
        commands.append([*PIP, "-e", "."])
    return commands


def is_allowed_install(command: list[str]) -> bool:
    """Executor-side check: only the venv command or ``pip install -r/-e <relative path>``."""
    if command == VENV:
        return True
    if command[: len(PIP)] != PIP or len(command) != len(PIP) + 2:
        return False
    flag, target = command[len(PIP) :]
    safe = (
        bool(target)
        and not target.startswith(("/", "~", "-"))
        and ".." not in target.split("/")
        and not (set(target) & set(";&|$`<>\n\r\\ "))
    )
    return flag in ("-r", "-e") and safe
