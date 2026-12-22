"""Structured outputs the model must return (SPEC §3.4). All fields are required (strict mode)."""

from pydantic import BaseModel, Field


class ErrorAnalysis(BaseModel):
    summary: str = Field(description="One or two sentences on what failed.")
    error_type: str = Field(description="e.g. ImportError, AssertionError, SyntaxError, ruff F401")
    error_messages: list[str] = Field(description="The key error lines, verbatim.")
    suspected_files: list[str] = Field(description="Repo-relative paths implicated by the log.")
    failing_tests: list[str] = Field(description="pytest node IDs that failed, if any.")
    is_code_problem: bool = Field(
        description="True if a change to the repository can fix it; false for infrastructure, "
        "network, runner, secrets or flaky external services."
    )


class RelevantFile(BaseModel):
    path: str
    reason: str


class ContextReport(BaseModel):
    relevant_files: list[RelevantFile] = Field(description="At most 10 files needed to fix it.")
    notes: str = Field(description="What you learned from the code.")


class RootCause(BaseModel):
    error_type: str
    root_cause: str = Field(description="The underlying cause, in one sentence.")
    affected_files: list[str] = Field(description="Files that must change to fix it.")
    explanation: str = Field(description="Plain-language explanation for a developer.")
    confidence: float = Field(description="0.0-1.0 estimate that this diagnosis is correct.")
    evidence: list[str] = Field(description="Log lines or code that support the diagnosis.")
    fix_strategy: str = Field(description="The minimal change that should fix it.")
    target_tests: list[str] = Field(
        description="The CI failing tests this diagnosis explains and the fix must make pass, "
        "copied exactly from the CI failing tests list. Empty if no failing test is involved."
    )


class FileEdit(BaseModel):
    path: str = Field(description="Repository-relative path of the file to change.")
    find: str = Field(
        description="Exact text to replace, copied from the file (it must appear exactly once). "
        "Empty only to create a new file."
    )
    replace: str = Field(description="The text that replaces it.")


class PatchProposal(BaseModel):
    edits: list[FileEdit] = Field(
        default_factory=list,
        description="The change as find/replace edits; BuildFix turns them into a diff.",
    )
    patch: str = Field(
        default="",
        description="Leave empty. (A unified diff is still accepted when there are no edits.)",
    )
    explanation: str = Field(description="What the patch changes and why it fixes the failure.")
    files_changed: list[str]
