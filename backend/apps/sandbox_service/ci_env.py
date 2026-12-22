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

``ci_workdir`` finds the failing step's ``working-directory`` (field test S10), so the check runs
where CI ran it. It returns "" (the repository root) unless exactly one value is found, it passes
``env_policy.check_workdir``, and it names a real directory in the checkout with no symlink on
the way.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .env_policy import (
    MAX_VALUE_CHARS,
    MAX_VARIABLES,
    EnvRejected,
    WorkdirRejected,
    check_env,
    check_workdir,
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
    "ci_workdir",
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


def _workflow(root: Path, workflow_name: str) -> dict[str, Any] | None:
    """The workflow named ``workflow_name`` in ``root`` (a repo checkout), or None when it
    can't be identified unambiguously."""
    folder = root / ".github" / "workflows"
    if folder.is_symlink() or not folder.is_dir():
        return None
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
    return matches[0] if len(matches) == 1 else None


def ci_environment(root: Path, workflow_name: str) -> dict[str, str]:
    """The safe, plain ``env:`` of the workflow named ``workflow_name`` in ``root`` (a repo
    checkout), or ``{}`` when it can't be identified unambiguously."""
    workflow = _workflow(root, workflow_name)
    if workflow is None:
        return {}
    env = _plain(workflow.get("env"))
    jobs = workflow.get("jobs")
    if isinstance(jobs, dict) and len(jobs) == 1:
        (job,) = jobs.values()
        if isinstance(job, dict):
            env.update(_plain(job.get("env")))
    return dict(sorted(env.items())[:MAX_VARIABLES])


def _default_dir(block: Any) -> Any:
    if isinstance(block, dict):
        run = block.get("defaults")
        if isinstance(run, dict) and isinstance(run.get("run"), dict):
            return run["run"].get("working-directory")
    return None


def _first_line(run: Any) -> str:
    if not isinstance(run, str):
        return ""
    for line in run.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _normal(value: Any) -> str | None:
    """A ``working-directory`` value written the way people do (``./tests/``) in the strict
    form, or None when it isn't a plain relative path."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if text in ("", "."):
        return ""
    try:
        return check_workdir(text)
    except WorkdirRejected:
        return None


def ci_workdir(root: Path, workflow_name: str, command: str | None) -> str:
    """The working directory of the step in workflow ``workflow_name`` whose ``run:`` starts
    with ``command`` (what the log's "Run ..." line shows), or "" for the repository root."""
    if not command:
        return ""
    workflow = _workflow(root, workflow_name)
    jobs = workflow.get("jobs") if workflow else None
    if not isinstance(jobs, dict):
        return ""
    found: set[Any] = set()
    for job in jobs.values():
        if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
            continue
        for step in job["steps"]:
            if isinstance(step, dict) and _first_line(step.get("run")) == command.strip():
                value = step.get("working-directory")
                if value is None:
                    value = _default_dir(job)
                if value is None and workflow is not None:
                    value = _default_dir(workflow)
                found.add(value if value is None or isinstance(value, str) else repr(value))
    if len(found) != 1:
        return ""
    (raw,) = found
    if raw is None:
        return ""
    relative = _normal(raw)
    if not relative:
        return ""
    path = root
    for part in relative.split("/"):
        path = path / part
        if path.is_symlink() or not path.is_dir():
            return ""
    return relative
