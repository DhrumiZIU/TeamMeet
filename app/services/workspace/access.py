"""
app/services/workspace/access.py — who may see / change which issue or project.

Built on app/core/security/scope.py (single source of truth for department isolation):
  • issue visibility = scope.scope_tasks(...) ∪ issues the actor watches; employees never see
    other people's un-sent drafts (legacy Module 7 rule)
  • out-of-scope ids raise 404 (IDOR-safe); auditors are read-only everywhere
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.security import scope
from app.db.models import RoleEnum, Task, User
from app.db.models_workspace import WsProject, WsWatcher
from app.services.workspace.constants import DRAFT_STATES


def _dept(value: str | None) -> str:
    return (value or "").strip().lower()


def issue_visibility(actor: User) -> ColumnElement:
    """WHERE clause restricting Task rows to the actor's scope (+ watched issues)."""
    scoped_ids = scope.scope_tasks(select(Task.id), actor)
    watched = select(WsWatcher.task_id).where(WsWatcher.user_id == actor.id)
    clause = or_(Task.id.in_(scoped_ids), Task.id.in_(watched))
    if actor.role == RoleEnum.employee:
        clause = and_(clause, or_(Task.workflow_state.is_(None), Task.workflow_state.not_in(DRAFT_STATES),
                                  Task.created_by == actor.id))
    return clause


async def watcher_ids(db: AsyncSession, task_id: str) -> list[str]:
    return list((await db.execute(select(WsWatcher.user_id).where(WsWatcher.task_id == task_id))).scalars().all())


async def load_issue(db: AsyncSession, actor: User, issue_ref: str) -> Task:
    """Fetch an issue by id or key, 404 when missing or out of scope."""
    ref = (issue_ref or "").strip()
    cond = Task.id == ref if _looks_uuid(ref) else Task.issue_key == ref.upper()[:32]
    task = (await db.execute(select(Task).where(cond))).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="Issue not found")
    assignee = await db.get(User, task.assignee_id) if task.assignee_id else None
    scope.require_view_task(actor, task, assignee, await watcher_ids(db, task.id))
    if (actor.role == RoleEnum.employee and (task.workflow_state or "") in DRAFT_STATES
            and task.created_by != actor.id):
        raise HTTPException(status_code=404, detail="Issue not found")
    return task


def _looks_uuid(ref: str) -> bool:
    return len(ref) == 36 and ref.count("-") == 4


async def can_write_issue(db: AsyncSession, actor: User, task: Task) -> bool:
    """Supervisor edit rights (scope.can_edit_task) or the issue's own assignee / reporter."""
    if actor.role in scope.READ_ONLY_ROLES:
        return False
    if task.assignee_id == actor.id or task.created_by == actor.id:
        return True
    assignee = await db.get(User, task.assignee_id) if task.assignee_id else None
    return scope.can_edit_task(actor, task, assignee)


async def require_write_issue(db: AsyncSession, actor: User, task: Task) -> None:
    scope.deny_read_only(actor)
    if not await can_write_issue(db, actor, task):
        raise HTTPException(status_code=403, detail="You cannot change this issue")


async def require_supervise_issue(db: AsyncSession, actor: User, task: Task) -> None:
    """Supervisor-only actions (delete, reassign to others)."""
    assignee = await db.get(User, task.assignee_id) if task.assignee_id else None
    scope.require_edit_task(actor, task, assignee)


def is_supervisor(actor: User) -> bool:
    return actor.role in (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin)


# ── Projects ──────────────────────────────────────────────────────────────────

def project_visibility(actor: User) -> ColumnElement:
    if actor.role in scope.ORG_WIDE or actor.role == RoleEnum.auditor:
        return WsProject.id.is_not(None)
    d = _dept(actor.department)
    return or_(WsProject.department.is_(None), WsProject.department == "",
               func.lower(func.trim(WsProject.department)) == d)


def can_view_project(actor: User, project: WsProject | None) -> bool:
    if project is None:
        return False
    if actor.role in scope.ORG_WIDE or actor.role == RoleEnum.auditor:
        return True
    return not _dept(project.department) or _dept(project.department) == _dept(actor.department)


def can_manage_project(actor: User, project: WsProject) -> bool:
    """Sprints, ranking, board operations."""
    if actor.role in scope.ORG_WIDE:
        return True
    return actor.role == RoleEnum.sub_manager and can_view_project(actor, project)


def can_configure_project(actor: User, project: WsProject) -> bool:
    """Workflow, automation and project settings."""
    if actor.role in scope.ORG_WIDE:
        return True
    return (actor.role == RoleEnum.sub_manager and bool(_dept(project.department))
            and _dept(project.department) == _dept(actor.department))


async def load_project(db: AsyncSession, actor: User, project_id: str) -> WsProject:
    project = await db.get(WsProject, project_id)
    if project is None or not can_view_project(actor, project):
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def require_manage_project(actor: User, project: WsProject) -> None:
    scope.deny_read_only(actor)
    if not can_manage_project(actor, project):
        raise HTTPException(status_code=403, detail="Only project supervisors can do this")


def require_configure_project(actor: User, project: WsProject) -> None:
    scope.deny_read_only(actor)
    if not can_configure_project(actor, project):
        raise HTTPException(status_code=403, detail="Only managers (or the department's sub-manager) can configure this project")
