from typing import Any

from django.conf import settings

from apps.agent_service.state import AgentState

from ..prompts import render, untrusted
from ..schemas import ContextReport
from ..tools import RepoTools
from .base import MAX_CONTEXT_CHARS, NodeContext, as_json, read_excerpt, system_prompt

MAX_FILES = 10
CONFIG_FILES = (
    "requirements.txt",
    "requirements-dev.txt",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
)


def retrieve_repository_context(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    workspace = ctx.workspace()
    analysis = state.get("error_analysis", {})
    parsed = state.get("parsed_log", {})
    seeds: list[str] = []
    for path in [
        *parsed.get("file_paths", []),
        *analysis.get("suspected_files", []),
        *(t.split("::")[0] for t in analysis.get("failing_tests", [])),
        *CONFIG_FILES,
    ]:
        if path not in seeds and read_excerpt(workspace, path, max_chars=1) is not None:
            seeds.append(path)

    tools = RepoTools(workspace, max_calls=settings.AGENT_MAX_TOOL_CALLS)
    user = render(
        "retrieve_context_user",
        analysis=as_json(analysis),
        seed_files=", ".join(seeds) or "none",
        listing=untrusted("repo_listing", tools.list_files(".", max_entries=400)[:8000]),
    )
    tools.calls_made = 0  # the listing above is not charged to the model's budget
    result = ctx.deps.llm.structured(
        system=system_prompt("retrieve_context"),
        user=user,
        schema=ContextReport,
        effort="medium",
        tools=tools.specs(),
        max_tool_calls=settings.AGENT_MAX_TOOL_CALLS,
    )
    ctx.track(result)
    report = result.value

    files: dict[str, str] = {}
    total = 0
    for path in [*(f.path for f in report.relevant_files), *seeds]:
        if path in files or len(files) >= MAX_FILES:
            continue
        content = read_excerpt(workspace, path)
        if content is None or total + len(content) > MAX_CONTEXT_CHARS:
            continue
        files[path] = content
        total += len(content)

    ctx.summary = f"{len(files)} file(s), {len(result.tool_calls)} tool call(s)"
    return {
        "workspace_path": str(workspace.root),
        "repository_context": {"files": files, "notes": report.notes},
    }
