"""Snippet edits (field test 2026-12-22): the model returns find/replace edits and BuildFix
builds the unified diff, so wrong line numbers and broken diff syntax can't happen."""

from pathlib import Path

import pytest

from apps.agent_service.edits import EditError, edits_to_patch
from apps.agent_service.patching import git_apply_check
from apps.agent_service.schemas import FileEdit
from apps.agent_service.workspace import Workspace

CART = "def cart_total(items):\n    return sum(items) + 1\n\n\ndef count(items):\n    return len(items)\n"


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    (tmp_path / "src/shop").mkdir(parents=True)
    (tmp_path / "src/shop/cart.py").write_text(CART)
    return Workspace(tmp_path)


def test_a_replacement_becomes_a_diff_that_applies(ws: Workspace) -> None:
    patch = edits_to_patch(
        ws, [FileEdit(path="src/shop/cart.py", find="sum(items) + 1", replace="sum(items)")]
    )
    assert patch.startswith("--- a/src/shop/cart.py\n+++ b/src/shop/cart.py\n@@")
    assert "-    return sum(items) + 1\n+    return sum(items)\n" in patch
    assert git_apply_check(ws, patch).ok


def test_several_edits_in_one_file_apply_in_order(ws: Workspace) -> None:
    patch = edits_to_patch(
        ws,
        [
            FileEdit(path="src/shop/cart.py", find="sum(items) + 1", replace="sum(items)"),
            FileEdit(path="src/shop/cart.py", find="len(items)", replace="len(list(items))"),
        ],
    )
    assert patch.count("--- a/src/shop/cart.py") == 1
    assert "+    return len(list(items))" in patch
    assert git_apply_check(ws, patch).ok


def test_a_new_file(ws: Workspace) -> None:
    patch = edits_to_patch(ws, [FileEdit(path="src/shop/util.py", find="", replace="X = 1\n")])
    assert patch.startswith("--- /dev/null\n+++ b/src/shop/util.py\n")
    assert git_apply_check(ws, patch).ok


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (FileEdit(path="src/shop/cart.py", find="not in the file", replace="x"), "not found"),
        (FileEdit(path="src/shop/cart.py", find="items)", replace="x"), "appears"),
        (FileEdit(path="../outside.py", find="a", replace="b"), "outside"),
        (FileEdit(path="src/shop/cart.py", find="", replace="x"), "already exists"),
        (FileEdit(path="src/shop/missing.py", find="a", replace="b"), "does not exist"),
        (
            FileEdit(path="src/shop/cart.py", find="sum(items)", replace="sum(items)"),
            "change nothing",
        ),
    ],
)
def test_unusable_edits_say_why(ws: Workspace, edit: FileEdit, message: str) -> None:
    with pytest.raises(EditError, match=message):
        edits_to_patch(ws, [edit])


def test_no_edits_is_an_error(ws: Workspace) -> None:
    with pytest.raises(EditError, match="no edits"):
        edits_to_patch(ws, [])


def test_an_edit_to_a_file_that_is_not_utf8_is_feedback_not_a_crash(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """audit_2 L3: a binary or Latin-1 file gives the model a clear message."""
    from apps.agent_service.edits import EditError, edits_to_patch
    from apps.agent_service.schemas import FileEdit
    from apps.agent_service.workspace import Workspace

    (tmp_path / "data.bin").write_bytes(b"\xff\xfe\x00 caf\xe9")
    with pytest.raises(EditError, match="not a UTF-8 text file"):
        edits_to_patch(Workspace(tmp_path), [FileEdit(path="data.bin", find="caf", replace="x")])
