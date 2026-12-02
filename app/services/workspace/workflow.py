"""
app/services/workspace/workflow.py — transition validators and workflow configuration.

Validators (in order):
  1. the target status exists in the project's workflow
  2. the transition is allowed (no transitions configured → everything allowed)
  3. Blocked-category targets require a blocker note
  4. Done-category targets require proof of work when the project's policy says so
  5. WIP limit of the target column (same project + same sprint/backlog): reject (409) or warn
"""
from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.auth import utcnow
from app.db.models import Task
from app.db.models_workspace import WsProject, WsWorkflowStatus, WsWorkflowTransition
from app.services.workspace import activity
from app.services.workspace.constants import CATEGORIES, CATEGORY_LEGACY, ISSUE_RAISED, LEGACY_STATUSES
from app.services.workspace.projects import Workflow, apply_status, get_workflow

MAX_STATUSES = 20


@dataclass
class TransitionCheck:
    target: WsWorkflowStatus
    warnings: list[str] = field(default_factory=list)
    noop: bool = False


async def wip_count(db: AsyncSession, task: Task, status_name: str) -> int:
    stmt = select(func.count(Task.id)).where(Task.ws_project_id == task.ws_project_id,
                                             func.lower(Task.ws_status) == status_name.lower(), Task.id != task.id)
    stmt = stmt.where(Task.sprint_id == task.sprint_id) if task.sprint_id else stmt.where(Task.sprint_id.is_(None))
    return int((await db.execute(stmt)).scalar_one())


async def check_transition(db: AsyncSession, task: Task, wf: Workflow, project: WsProject, to_name: str,
                           blocker_note: str | None = None, proof: str | None = None) -> TransitionCheck:
    target = wf.by_name(to_name)
    if target is None:
        raise HTTPException(status_code=422, detail=f"Unknown status '{(to_name or '')[:64]}' for project {project.key}.")
    if task.ws_status and task.ws_status.lower() == target.name.lower():
        return TransitionCheck(target, noop=True)
    if not wf.allows(task.ws_status, target.name):
        raise HTTPException(status_code=409, detail=f"Transition '{task.ws_status}' → '{target.name}' is not allowed by the workflow.")
    if target.category == "blocked" and not (blocker_note or "").strip():
        raise HTTPException(status_code=422, detail="Moving to a Blocked status requires a blocker note.")
    if target.category == "done" and project.require_proof_for_done and not ((proof or task.proof_of_work or "").strip()):
        raise HTTPException(status_code=422, detail="This project requires proof of work before an issue can be Done.")
    warnings: list[str] = []
    if target.wip_limit:
        count = await wip_count(db, task, target.name)
        if count >= target.wip_limit:
            msg = f"WIP limit reached for '{target.name}' ({count}/{target.wip_limit})."
            if project.wip_mode == "reject":
                raise HTTPException(status_code=409, detail=msg)
            warnings.append(msg)
    return TransitionCheck(target, warnings)


def apply_transition(db: AsyncSession, task: Task, target: WsWorkflowStatus, actor_id: str | None,
                     blocker_note: str | None = None, proof: str | None = None,
                     source: str | None = None) -> dict:
    """Mutate the task (legacy fields included) and log the change. Returns {"status": (old, new)}."""
    old_name, old_cat = task.ws_status, task.ws_category
    if old_cat == "blocked" and target.category != "blocked":
        task.issue_note = None
        if task.workflow_state == ISSUE_RAISED:
            task.workflow_state = "Accepted" if task.accepted else "Sent"
    if target.category == "blocked":
        task.issue_note = blocker_note.strip()[:2000] if blocker_note else task.issue_note
        activity.record(db, task.id, actor_id, "blocker", None, task.issue_note)
    if proof and proof.strip():
        task.proof_of_work = proof.strip()[:4000]
    task.status = target.legacy_status
    task.updated_at = utcnow()
    apply_status(task, target)
    meta = {"from_cat": old_cat, "to_cat": target.category}
    if source:
        meta["source"] = source
    activity.record(db, task.id, actor_id, "status", old_name, target.name, meta=meta)
    return {"status": (old_name, target.name)}


# ── Workflow configuration ─────────────────────────────────────────────────────

def _validate_statuses(statuses: list[dict]) -> None:
    if not 2 <= len(statuses) <= MAX_STATUSES:
        raise HTTPException(422, f"A workflow needs between 2 and {MAX_STATUSES} statuses.")
    names = [str(s.get("name") or "").strip() for s in statuses]
    if any(not n or len(n) > 64 for n in names):
        raise HTTPException(422, "Every status needs a name (max 64 characters).")
    if len({n.lower() for n in names}) != len(names):
        raise HTTPException(422, "Status names must be unique.")
    for s in statuses:
        if s.get("category") not in CATEGORIES:
            raise HTTPException(422, f"Category must be one of {', '.join(CATEGORIES)}.")
        legacy = s.get("legacy_status") or CATEGORY_LEGACY[s["category"]]
        if legacy not in LEGACY_STATUSES:
            raise HTTPException(422, f"legacy_status must be one of {', '.join(LEGACY_STATUSES)}.")
        wip = s.get("wip_limit")
        if wip is not None and (not isinstance(wip, int) or not 0 < wip <= 999):
            raise HTTPException(422, "WIP limits must be whole numbers between 1 and 999 (or empty).")
    cats = {s["category"] for s in statuses}
    if "todo" not in cats or "done" not in cats:
        raise HTTPException(422, "A workflow needs at least one To Do and one Done status.")


async def replace_workflow(db: AsyncSession, project: WsProject, statuses: list[dict],
                           transitions: list[dict]) -> Workflow:
    """Replace statuses/transitions. Renames (matched by id) are applied to existing issues; issues in a
    removed status move to the first status of the same category."""
    _validate_statuses(statuses)
    old = await get_workflow(db, project.id)
    old_by_id = {s.id: s for s in old.statuses}
    names = {str(s["name"]).strip().lower() for s in statuses}
    for t in transitions:
        if str(t.get("to_status") or "").strip().lower() not in names or (
                t.get("from_status") and str(t["from_status"]).strip().lower() not in names):
            raise HTTPException(422, "Transitions must reference statuses of this workflow.")
    renames: dict[str, str] = {}
    keep_ids = set()
    new_rows: list[WsWorkflowStatus] = []
    for pos, s in enumerate(statuses):
        row = old_by_id.get(s.get("id") or "")
        name = str(s["name"]).strip()
        if row is None:
            row = WsWorkflowStatus(project_id=project.id)
            db.add(row)
        else:
            keep_ids.add(row.id)
            if row.name != name:
                renames[row.name] = name
        row.name, row.category, row.position = name, s["category"], pos
        row.legacy_status = s.get("legacy_status") or CATEGORY_LEGACY[s["category"]]
        row.wip_limit = s.get("wip_limit")
        new_rows.append(row)
    for old_name, new_name in renames.items():
        await db.execute(update(Task).where(Task.ws_project_id == project.id, Task.ws_status == old_name)
                         .values(ws_status=new_name).execution_options(synchronize_session=False))
    removed = [s for s in old.statuses if s.id not in keep_ids]
    for s in removed:
        fallback = next((r for r in new_rows if r.category == s.category), new_rows[0])
        await db.execute(update(Task).where(Task.ws_project_id == project.id, Task.ws_status == s.name)
                         .values(ws_status=fallback.name, ws_category=fallback.category)
                         .execution_options(synchronize_session=False))
        await db.delete(s)
    await db.execute(delete(WsWorkflowTransition).where(WsWorkflowTransition.project_id == project.id))
    for t in transitions[:400]:
        db.add(WsWorkflowTransition(project_id=project.id, from_status=(str(t["from_status"]).strip() or None)
                                    if t.get("from_status") else None, to_status=str(t["to_status"]).strip()))
    await db.flush()
    return await get_workflow(db, project.id)


def workflow_to_dict(wf: Workflow, project: WsProject) -> dict:
    return {
        "project_id": project.id,
        "wip_mode": project.wip_mode,
        "require_proof_for_done": bool(project.require_proof_for_done),
        "statuses": [{"id": s.id, "name": s.name, "category": s.category, "legacy_status": s.legacy_status,
                      "position": s.position, "wip_limit": s.wip_limit} for s in wf.statuses],
        "transitions": [{"from_status": t.from_status, "to_status": t.to_status} for t in wf.transitions],
    }
