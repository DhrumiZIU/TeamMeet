"""
app/core/security/scope.py
Centralised RBAC + Sub-Manager department scoping (SECURITY item 5).

Every router asks THIS module "may actor X see/act on Y?" instead of re-implementing
department checks. The rules:

  admin        — org-wide, but never hosts meetings
  manager      — org-wide
  sub_manager  — only users/tasks/meetings inside their own department; never auditors
  employee     — only themselves (and tasks assigned to / created by / watched by them)
  auditor      — read-only org-wide visibility of governance data; never writes

Query helpers return SQLAlchemy statements with the scope applied as WHERE clauses
(always parameterised — no string-built SQL).
"""
from __future__ import annotations

from typing import Iterable, Optional

from fastapi import HTTPException
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.sql import Select

from app.db.models import RoleEnum, Task, User

SUPERVISORS = (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin)
ORG_WIDE = (RoleEnum.manager, RoleEnum.admin)
READ_ONLY_ROLES = (RoleEnum.auditor,)


def _dept(v: Optional[str]) -> str:
    return (v or "").strip().lower()


def same_department(a: User, b: User) -> bool:
    return bool(_dept(a.department)) and _dept(a.department) == _dept(b.department)


# ── User visibility ───────────────────────────────────────────────────────────

def can_view_user(actor: User, target: Optional[User]) -> bool:
    if target is None:
        return False
    if actor.id == target.id:
        return True
    if actor.role in ORG_WIDE or actor.role == RoleEnum.auditor:
        return True
    if actor.role == RoleEnum.sub_manager:
        return same_department(actor, target) and target.role != RoleEnum.auditor
    return False


def can_manage_user(actor: User, target: Optional[User]) -> bool:
    """Write access to another account (freeze, reset, assign work, override attendance…)."""
    if target is None or actor.role in READ_ONLY_ROLES:
        return False
    if actor.role == RoleEnum.admin:
        return True
    if actor.role == RoleEnum.manager:
        return target.role not in (RoleEnum.admin, RoleEnum.auditor)
    if actor.role == RoleEnum.sub_manager:
        return same_department(actor, target) and target.role in (RoleEnum.employee,)
    return False


def require_view_user(actor: User, target: Optional[User]) -> User:
    if not can_view_user(actor, target):
        # 404 (not 403) for other-department / unknown ids so ids cannot be probed (IDOR).
        raise HTTPException(status_code=404, detail="User not found")
    return target  # type: ignore[return-value]


def require_manage_user(actor: User, target: Optional[User]) -> User:
    if target is None or not can_view_user(actor, target):
        raise HTTPException(status_code=404, detail="User not found")
    if not can_manage_user(actor, target):
        raise HTTPException(status_code=403, detail="Insufficient permissions for this account")
    return target


def scope_users(stmt: Select, actor: User) -> Select:
    """Apply visibility to a select(User) statement."""
    if actor.role in ORG_WIDE or actor.role == RoleEnum.auditor:
        return stmt
    if actor.role == RoleEnum.sub_manager:
        d = _dept(actor.department)
        if not d:
            return stmt.where(User.id == actor.id)
        return stmt.where(func.lower(func.trim(User.department)) == d, User.role != RoleEnum.auditor)
    return stmt.where(User.id == actor.id)


def filter_users(actor: User, users: Iterable[User]) -> list[User]:
    """In-memory equivalent of scope_users (used by the legacy visible_users_for_actor)."""
    return [u for u in users if can_view_user(actor, u) and (actor.role != RoleEnum.sub_manager or u.role != RoleEnum.auditor)]


# ── Task / issue visibility ───────────────────────────────────────────────────

def scope_tasks(stmt: Select, actor: User) -> Select:
    """Apply visibility to a select(Task) statement (joins User for department scope)."""
    if actor.role in ORG_WIDE or actor.role == RoleEnum.auditor:
        return stmt
    if actor.role == RoleEnum.sub_manager:
        d = _dept(actor.department)
        dept_users = select(User.id).where(func.lower(func.trim(User.department)) == d) if d else None
        if dept_users is None:
            return stmt.where(or_(Task.created_by == actor.id, Task.assignee_id == actor.id))
        return stmt.where(or_(Task.assignee_id.in_(dept_users), Task.created_by == actor.id))
    return stmt.where(or_(Task.assignee_id == actor.id, Task.created_by == actor.id))


def can_view_task(actor: User, task: Optional[Task], assignee: Optional[User] = None,
                  watcher_ids: Iterable[str] = ()) -> bool:
    if task is None:
        return False
    if actor.role in ORG_WIDE or actor.role == RoleEnum.auditor:
        return True
    if task.assignee_id == actor.id or task.created_by == actor.id or actor.id in set(watcher_ids):
        return True
    if actor.role == RoleEnum.sub_manager and assignee is not None:
        return same_department(actor, assignee)
    return False


def can_edit_task(actor: User, task: Optional[Task], assignee: Optional[User] = None) -> bool:
    """Supervisor-level edit (fields, reassignment, delete). Assignees use the status/proof endpoints."""
    if task is None or actor.role in READ_ONLY_ROLES:
        return False
    if actor.role in ORG_WIDE:
        return True
    if actor.role == RoleEnum.sub_manager:
        return task.created_by == actor.id or (assignee is not None and same_department(actor, assignee))
    return False


def require_view_task(actor: User, task: Optional[Task], assignee: Optional[User] = None,
                      watcher_ids: Iterable[str] = ()) -> Task:
    if not can_view_task(actor, task, assignee, watcher_ids):
        raise HTTPException(status_code=404, detail="Task not found")
    return task  # type: ignore[return-value]


def require_edit_task(actor: User, task: Optional[Task], assignee: Optional[User] = None) -> Task:
    if task is None or not can_view_task(actor, task, assignee):
        raise HTTPException(status_code=404, detail="Task not found")
    if not can_edit_task(actor, task, assignee):
        raise HTTPException(status_code=403, detail="Insufficient permissions for this task")
    return task


# ── Generic helpers ───────────────────────────────────────────────────────────

def deny_read_only(actor: User) -> None:
    """Auditor is strictly read-only — call at the top of every write handler that auditors can reach."""
    if actor.role in READ_ONLY_ROLES:
        raise HTTPException(status_code=403, detail="Auditor accounts are read-only")


def can_host_meeting(actor: User) -> bool:
    """Admin stays excluded from hosting meetings; auditors never host."""
    return actor.role in (RoleEnum.sub_manager, RoleEnum.manager)


def nothing() -> object:
    """A WHERE clause that matches no rows (for explicit deny-all scopes)."""
    return false()


__all__ = [
    "SUPERVISORS", "ORG_WIDE", "READ_ONLY_ROLES", "same_department",
    "can_view_user", "can_manage_user", "require_view_user", "require_manage_user", "scope_users", "filter_users",
    "scope_tasks", "can_view_task", "can_edit_task", "require_view_task", "require_edit_task",
    "deny_read_only", "can_host_meeting", "nothing", "and_",
]
