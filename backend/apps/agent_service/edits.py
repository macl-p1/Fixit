"""Snippet edits -> unified diff (field test 2026-12-22). Models write find/replace edits far
more reliably than unified diffs (wrong line numbers and broken hunks made many patches fail to
apply). BuildFix applies the edits to copies of the files in memory and builds the diff itself
with difflib; the patch rules, ``git apply --check`` and sandbox validation then run on that diff
exactly as before. Nothing is written to the workspace here."""

from __future__ import annotations

import difflib
from collections.abc import Sequence

from .schemas import FileEdit
from .workspace import Workspace, WorkspaceError


class EditError(ValueError):
    """An edit that can't be applied; the message goes back to the model as feedback."""


def _apply(path: str, text: str | None, edit: FileEdit) -> str:
    if text is None:
        if edit.find:
            raise EditError(f"{path} does not exist; to create it, leave find empty")
        return edit.replace
    if not edit.find:
        raise EditError(f"{path} already exists; give the exact text to replace")
    count = text.count(edit.find)
    if count == 0:
        raise EditError(
            f"the text to find was not found in {path}; copy it exactly from the file, "
            "including indentation"
        )
    if count > 1:
        raise EditError(
            f"the text to find appears {count} times in {path}; include more surrounding lines "
            "so it matches once"
        )
    return text.replace(edit.find, edit.replace, 1)


def edits_to_patch(workspace: Workspace, edits: Sequence[FileEdit]) -> str:
    if not edits:
        raise EditError("no edits were given")
    originals: dict[str, str | None] = {}
    current: dict[str, str | None] = {}
    for edit in edits:
        path = edit.path.strip().removeprefix("./")
        try:
            target = workspace.resolve(path)
        except WorkspaceError:
            raise EditError(f"{edit.path} is outside the repository") from None
        if path not in current:
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise EditError(f"{path} is not a regular file")
            try:
                text = target.read_text(encoding="utf-8") if target.is_file() else None
            except UnicodeDecodeError:  # audit_2 L3: feedback for the model, not a crash
                raise EditError(
                    f"{path} is not a UTF-8 text file; BuildFix can't edit it"
                ) from None
            originals[path] = current[path] = text
        current[path] = _apply(path, current[path], edit)
    parts: list[str] = []
    for path, before in originals.items():
        after = current[path] or ""
        if before == after:
            raise EditError(f"the edits to {path} change nothing")
        old = (before or "").splitlines(keepends=True)
        new = after.splitlines(keepends=True)
        if old and not old[-1].endswith("\n"):
            old[-1] += "\n\\ No newline at end of file\n"
        if new and not new[-1].endswith("\n"):
            new[-1] += "\n\\ No newline at end of file\n"
        diff = difflib.unified_diff(
            old,
            new,
            fromfile="/dev/null" if before is None else f"a/{path}",
            tofile=f"b/{path}",
            n=3,
        )
        parts.append("".join(diff))
    return "".join(parts)
