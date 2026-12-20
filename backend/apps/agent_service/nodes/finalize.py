from pathlib import Path
from typing import Any

from apps.agent_service.state import AgentState
from apps.investigations.models import InvestigationStatus as S
from apps.investigations.status import FINAL_STATUSES, transition

from ..workspace import Workspace
from .base import NodeContext


def finalize_investigation(state: AgentState, ctx: NodeContext) -> dict[str, Any]:
    target = S(state.get("final_status") or S.FAILED)
    reason = str(state.get("status_reason") or "")
    inv = ctx.investigation
    inv.refresh_from_db()
    if inv.status != target and inv.status not in FINAL_STATUSES:
        transition(inv, target, reason=reason)

    path = state.get("workspace_path")
    if path and Path(path).exists():
        Workspace(Path(path)).cleanup()
    ctx.summary = f"{target}: {reason[:200]}"
    return {"final_status": target}
