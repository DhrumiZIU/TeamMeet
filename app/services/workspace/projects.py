"""
app/services/workspace/projects.py — projects, workflows, lazy back-fill and legacy-status reconcile.

Back-compat contract:
  • every pre-existing task lands in the default project "TM" and gets a key lazily (idempotent)
  • legacy endpoints keep writing Task.status ("Pending" / "In Progress" / "Completed") and the
    "Issue Raised" flag; `reconcile` maps those writes back onto the project's workflow status
  • workspace transitions write Task.status through each status's `legacy_status`
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.auth import utcnow
from app.db.models import Task
from app.db.models_workspace import WsProject, WsWorkflowStatus, WsWorkflowTransition
from app.services.workspace import activity
from app.services.workspace.constants import (
    DEFAULT_PROJECT_KEY,
    DEFAULT_PROJECT_NAME,
    DEFAULT_WORKFLOW,
    ISSUE_RAISED,
    legacy_signature,
)

_RANK_STEP = 1000.0


@dataclass
class Workflow:
    project_id: str
    statuses: list[WsWorkflowStatus]
    transitions: list[WsWorkflowTransition] = field(default_factory=list)

    def by_name(self, name: str | None) -> WsWorkflowStatus | None:
        low = (name or "").strip().lower()
        return next((s for s in self.statuses if s.name.lower() == low), None)

    def first(self, category: str) -> WsWorkflowStatus | None:
        return next((s for s in self.statuses if s.category == category), None)

    def initial(self) -> WsWorkflowStatus:
        return self.first("todo") or self.statuses[0]

    def allows(self, from_name: str | None, to_name: str) -> bool:
        if not self.transitions:
            return True
        low_from, low_to = (from_name or "").lower(), to_name.lower()
        return any(t.to_status.lower() == low_to and (t.from_status is None or t.from_status.lower() == low_from)
                   for t in self.transitions)

    def for_legacy(self, task: Task) -> WsWorkflowStatus:
        """Best workflow status for a task whose legacy fields were changed outside the workspace."""
        if task.workflow_state == ISSUE_RAISED and task.status != "Completed" and self.first("blocked"):
            return self.first("blocked")  # type: ignore[return-value]
        wanted = {"Pending": "todo", "In Progress": "progress", "Completed": "done"}.get(task.status or "Pending", "todo")
        return (self.first(wanted)
                or next((s for s in self.statuses if s.legacy_status == task.status), None)
                or self.initial())


async def get_workflow(db: AsyncSession, project_id: str) -> Workflow:
    statuses = list((await db.execute(
        select(WsWorkflowStatus).where(WsWorkflowStatus.project_id == project_id)
        .order_by(WsWorkflowStatus.position, WsWorkflowStatus.name)
    )).scalars().all())
    transitions = list((await db.execute(
        select(WsWorkflowTransition).where(WsWorkflowTransition.project_id == project_id)
    )).scalars().all())
    return Workflow(project_id, statuses, transitions)


def add_default_workflow(db: AsyncSession, project_id: str) -> None:
    for pos, (name, cat, legacy, wip) in enumerate(DEFAULT_WORKFLOW):
        db.add(WsWorkflowStatus(project_id=project_id, name=name, category=cat, legacy_status=legacy,
                                position=pos, wip_limit=wip))


async def create_project(db: AsyncSession, key: str, name: str, created_by: str | None = None,
                         description: str | None = None, department: str | None = None,
                         lead_id: str | None = None, is_default: bool = False) -> WsProject:
    project = WsProject(key=key, name=name, description=description, department=department or None,
                        lead_id=lead_id, created_by=created_by, is_default=is_default, next_number=0)
    db.add(project)
    await db.flush()
    add_default_workflow(db, project.id)
    await db.flush()
    return project


async def ensure_default_project(db: AsyncSession) -> WsProject:
    project = (await db.execute(select(WsProject).where(WsProject.is_default.is_(True)).limit(1))).scalar_one_or_none()
    if project:
        return project
    project = (await db.execute(select(WsProject).where(WsProject.key == DEFAULT_PROJECT_KEY))).scalar_one_or_none()
    if project:
        project.is_default = True
        await db.flush()
        return project
    try:
        project = await create_project(db, DEFAULT_PROJECT_KEY, DEFAULT_PROJECT_NAME, is_default=True,
                                       description="Default project — every legacy task lives here.")
        await db.commit()
    except IntegrityError:  # a concurrent request created it first
        await db.rollback()
        project = (await db.execute(select(WsProject).where(WsProject.key == DEFAULT_PROJECT_KEY))).scalar_one()
    return project


async def allocate_number(db: AsyncSession, project_id: str) -> int:
    """Atomically take the next issue number of a project (UPDATE … RETURNING; no read-modify-write race)."""
    res = await db.execute(
        update(WsProject).where(WsProject.id == project_id)
        .values(next_number=WsProject.next_number + 1)
        .returning(WsProject.next_number)
        .execution_options(synchronize_session=False)
    )
    return int(res.scalar_one())


async def assign_key(db: AsyncSession, task: Task, project: WsProject) -> None:
    number = await allocate_number(db, project.id)
    task.ws_project_id = project.id
    task.issue_number = number
    task.issue_key = f"{project.key}-{number}"
    if task.backlog_rank is None:
        task.backlog_rank = number * _RANK_STEP
    if not task.issue_type:
        task.issue_type = "Task"


def apply_status(task: Task, status: WsWorkflowStatus, now=None) -> None:
    """Write the workflow status plus its legacy mapping and flow timestamps onto a task."""
    now = now or utcnow()
    task.ws_status = status.name
    task.ws_category = status.category
    if status.category == "progress" and task.started_at is None:
        task.started_at = now
    if status.category == "done":
        task.resolved_at = task.resolved_at or now
    else:
        task.resolved_at = None
    task.ws_status_legacy = legacy_signature(task.status, task.workflow_state)


async def backfill(db: AsyncSession) -> int:
    """Give every task without a project/key one in the default project (idempotent)."""
    missing = list((await db.execute(
        select(Task).where(or_(Task.ws_project_id.is_(None), Task.issue_key.is_(None))).order_by(Task.created_at)
    )).scalars().all())
    if not missing:
        return 0
    default = await ensure_default_project(db)
    projects = {default.id: default}
    for task in missing:
        project = projects.get(task.ws_project_id or "") or (await db.get(WsProject, task.ws_project_id)
                                                              if task.ws_project_id else None) or default
        projects[project.id] = project
        await assign_key(db, task, project)
    await db.flush()
    return len(missing)


def _out_of_sync():
    sig = func.coalesce(Task.status, "Pending") + case((Task.workflow_state == ISSUE_RAISED, "!"), else_="")
    return or_(Task.ws_status.is_(None), Task.ws_status_legacy.is_(None), Task.ws_status_legacy != sig)


async def reconcile(db: AsyncSession) -> int:
    """Map legacy status writes (old endpoints / UI) onto workflow statuses."""
    rows = list((await db.execute(select(Task).where(Task.ws_project_id.is_not(None), _out_of_sync()))).scalars().all())
    cache: dict[str, Workflow] = {}
    now = utcnow()
    for task in rows:
        wf = cache.get(task.ws_project_id) or await get_workflow(db, task.ws_project_id)
        cache[task.ws_project_id] = wf
        if not wf.statuses:
            continue
        current = wf.by_name(task.ws_status)
        target = wf.for_legacy(task)
        if current is not None and task.ws_status_legacy is None and current.legacy_status == task.status:
            target = current
        before = (task.ws_status, task.ws_category)
        apply_status(task, target, now=task.updated_at if target.category == "done" and task.status == "Completed" else now)
        if before[0] is not None and before[0] != target.name:
            activity.record(db, task.id, None, "status", before[0], target.name,
                            meta={"from_cat": before[1], "to_cat": target.category, "source": "legacy"})
    if rows:
        await db.flush()
    return len(rows)


async def ensure_ready(db: AsyncSession) -> None:
    """Cheap per-request upkeep: default project, lazy keys, legacy reconcile."""
    await ensure_default_project(db)
    changed = await backfill(db)
    changed += await reconcile(db)
    if changed:
        await db.commit()


async def renumber_ranks(db: AsyncSession, project_id: str) -> None:
    rows = list((await db.execute(
        select(Task).where(Task.ws_project_id == project_id).order_by(Task.backlog_rank.asc().nulls_last(), Task.created_at)
    )).scalars().all())
    for i, task in enumerate(rows, start=1):
        task.backlog_rank = i * _RANK_STEP
    await db.flush()


RANK_STEP = _RANK_STEP
