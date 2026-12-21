"""CI env pass-through (SPEC §3.6): plain ``env:`` values from the failing workflow reach the
sandbox's test step, so a fix that sets an environment variable in CI can be validated.

``ci_environment`` runs on the app side (agent worker) and is lenient: it reads the workflow,
keeps what is safe and drops the rest. ``check_env`` is the strict check the runner and the
executor apply again to whatever reaches them. Neither ever passes on:

- GitHub expressions (``${{ ... }}``): secrets, tokens, matrix values. They don't resolve
  outside Actions, and secrets must never reach a sandbox anyway.
- variables that change how Python, pip, the shell, git, TLS or the network behave, or that
  GitHub / BuildFix reserve. The executor's own environment is applied on top regardless.

Only the workflow-level ``env:`` and, when the workflow has exactly one job, that job's ``env:``
are used. Step-level env, ``$GITHUB_ENV`` writes and matrices are not replicated.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .env_policy import (
    MAX_VALUE_CHARS,
    MAX_VARIABLES,
    EnvRejected,
    check_env,
    name_ok,
    value_ok,
)

__all__ = [
    "MAX_VALUE_CHARS",
    "MAX_VARIABLES",
    "MAX_WORKFLOW_BYTES",
    "EnvRejected",
    "check_env",
    "ci_environment",
]

MAX_WORKFLOW_BYTES = 256 * 1024
MAX_WORKFLOW_FILES = 50


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader without anchors/aliases (no expansion bombs) and no custom tags."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()  # type: ignore[no-untyped-call]
            raise yaml.composer.ComposerError(
                None, None, "aliases are not allowed", event.start_mark
            )
        return super().compose_node(parent, index)


def _load(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > MAX_WORKFLOW_BYTES:
            return None
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_NoAliasLoader)  # noqa: S506
    except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _as_text(value: Any) -> str | None:
    if isinstance(value, bool):  # how Actions renders YAML booleans
        return "true" if value else "false"
    if isinstance(value, int | float | str):
        return str(value)
    return None


def _plain(env: Any) -> dict[str, str]:
    if not isinstance(env, dict):
        return {}
    out: dict[str, str] = {}
    for name, raw in env.items():
        value = _as_text(raw)
        if isinstance(name, str) and name_ok(name) and value is not None and value_ok(value):
            out[name] = value
    return out


def ci_environment(root: Path, workflow_name: str) -> dict[str, str]:
    """The safe, plain ``env:`` of the workflow named ``workflow_name`` in ``root`` (a repo
    checkout), or ``{}`` when it can't be identified unambiguously."""
    folder = root / ".github" / "workflows"
    if folder.is_symlink() or not folder.is_dir():
        return {}
    files = sorted(p for p in folder.iterdir() if p.suffix in (".yml", ".yaml"))
    matches: list[dict[str, Any]] = []
    for path in files[:MAX_WORKFLOW_FILES]:
        data = _load(path)
        if data is None:
            continue
        declared = data.get("name")
        name = declared if isinstance(declared, str) else f".github/workflows/{path.name}"
        if name == workflow_name:
            matches.append(data)
    if len(matches) != 1:
        return {}
    workflow = matches[0]
    env = _plain(workflow.get("env"))
    jobs = workflow.get("jobs")
    if isinstance(jobs, dict) and len(jobs) == 1:
        (job,) = jobs.values()
        if isinstance(job, dict):
            env.update(_plain(job.get("env")))
    return dict(sorted(env.items())[:MAX_VARIABLES])
