"""Read-only repository tools the model may call (SPEC §4.3, CLAUDE.md invariant 3).

They only list, read and search files inside the workspace. Every call is counted against a
budget, and every output is size-capped. Errors are returned as text for the model.
"""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .llm.base import Tool
from .redact import is_secret_file, redact_code, redact_file
from .workspace import Workspace, WorkspaceError

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    ".eggs",
}
MAX_FILE_BYTES = 1_000_000


class RepoTools:
    def __init__(
        self, workspace: Workspace, *, max_calls: int = 15, max_output_chars: int = 20_000
    ) -> None:
        self.workspace = workspace
        self.max_calls = max_calls
        self.max_output_chars = max_output_chars
        self.calls_made = 0

    # -- dispatch ---------------------------------------------------------------------------

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        handlers: dict[str, Callable[..., str]] = {
            "list_files": self.list_files,
            "read_file": self.read_file,
            "search_code": self.search_code,
        }
        if name not in handlers:
            return f"ERROR: unknown tool {name!r}"
        if self.calls_made >= self.max_calls:
            return "ERROR: tool budget exhausted; answer with what you have."
        self.calls_made += 1
        try:
            return handlers[name](**{k: v for k, v in arguments.items() if v is not None})
        except TypeError:
            return f"ERROR: invalid arguments for {name}: {json.dumps(arguments)[:200]}"

    def specs(self) -> list[Tool]:
        def nullable(kind: str, description: str) -> dict[str, Any]:
            return {"type": [kind, "null"], "description": description}

        return [
            Tool(
                name="list_files",
                description="List files under a directory of the repository (recursive).",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Directory, e.g. '.'"}
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.call("list_files", args),
            ),
            Tool(
                name="read_file",
                description="Read a text file from the repository, with line numbers.",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Repo-relative file path"},
                        "start_line": nullable("integer", "First line (1-based), or null"),
                        "end_line": nullable("integer", "Last line, or null for the end"),
                    },
                    "required": ["path", "start_line", "end_line"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.call("read_file", args),
            ),
            Tool(
                name="search_code",
                description="Search the repository for a literal string (not a regex).",
                parameters={
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Literal text to find"},
                        "path": nullable("string", "Directory to search, or null for all"),
                    },
                    "required": ["pattern", "path"],
                    "additionalProperties": False,
                },
                handler=lambda args: self.call("search_code", args),
            ),
        ]

    # -- tools ------------------------------------------------------------------------------

    def list_files(self, path: str = ".", max_entries: int = 300) -> str:
        try:
            base = self.workspace.resolve(path) if path not in ("", ".") else self.workspace.root
        except WorkspaceError as exc:
            return f"ERROR: {exc}"
        if not base.is_dir():
            return f"ERROR: not a directory: {path}"
        entries = [self._rel(p) for p in self._walk(base)]
        listing = "\n".join(entries[:max_entries])
        if len(entries) > max_entries:
            listing += f"\n… {len(entries) - max_entries} more files"
        return self._cap(listing or "(empty)")

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        try:
            target = self.workspace.resolve(path)
        except WorkspaceError as exc:
            return f"ERROR: {exc}"
        if not target.is_file() or is_secret_file(target.name):
            return f"ERROR: no such file: {path}"
        if target.stat().st_size > MAX_FILE_BYTES:
            return f"ERROR: file too large to read: {path}"
        lines = target.read_text(errors="replace").splitlines()
        start = max(1, start_line)
        end = min(len(lines), end_line or len(lines))
        body = "\n".join(
            f"{n}: {redact_file(target.name, lines[n - 1])}" for n in range(start, end + 1)
        )
        return self._cap(f"{path} (lines {start}-{end} of {len(lines)})\n{body}")

    def search_code(self, pattern: str, path: str = ".", max_hits: int = 50) -> str:
        if not pattern:
            return "ERROR: empty pattern"
        try:
            base = self.workspace.resolve(path) if path not in ("", ".") else self.workspace.root
        except WorkspaceError as exc:
            return f"ERROR: {exc}"
        hits: list[str] = []
        for file in self._walk(base):
            if file.stat().st_size > MAX_FILE_BYTES:
                continue
            try:
                text = file.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if pattern in line:
                    shown = redact_file(file.name, line.strip())[:200]
                    hits.append(f"{self._rel(file)}:{number}: {shown}")
                    if len(hits) >= max_hits:
                        return self._cap("\n".join(hits) + "\n… more matches truncated")
        return self._cap("\n".join(hits)) if hits else "No matches."

    # -- helpers ----------------------------------------------------------------------------

    def _walk(self, base: Path) -> Iterator[Path]:
        for item in sorted(base.iterdir()):
            if item.is_symlink():
                continue
            if item.is_dir():
                if item.name not in SKIP_DIRS:
                    yield from self._walk(item)
            elif item.is_file() and not is_secret_file(item.name):
                yield item

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.workspace.root).as_posix()

    def _cap(self, text: str) -> str:
        text = redact_code(text)  # every tool result reaching the model (audit_1 M1)
        if len(text) <= self.max_output_chars:
            return text
        return text[: self.max_output_chars] + "\n… [output truncated]"
