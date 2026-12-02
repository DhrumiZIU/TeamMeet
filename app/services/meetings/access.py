"""
Meeting visibility & write scope (scope.py rules applied to meetings).

  manager / admin / auditor  view every meeting
  sub_manager                meetings of their own department, or hosted by them
  employee                   meetings they took part in (speaker or owner of a proposal) — and, inside
                             those, only the review items they own
  writes                     host or a supervisor in scope (manager org-wide, sub_manager same department);
                             employees may only decide/edit review items they own (never re-assign);
                             auditor is read-only; admin views/exports but never hosts or decides
Out-of-scope ids → 404 (IDOR-safe).
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.scope import ORG_WIDE, can_manage_user, deny_read_only
from app.db.models import RoleEnum, User
from app.db.models_meetings import Meeting, MeetingReviewItem


def _dept(v) -> str:
    return (v or "").strip().lower()


def participant_token(user_id: str) -> str:
    return f"%,{user_id},%"


def scope_meetings(stmt, actor: User):
    if actor.role in ORG_WIDE or actor.role == RoleEnum.auditor:
        return stmt
    if actor.role == RoleEnum.sub_manager:
        d = _dept(actor.department)
        conds = [Meeting.host_id == actor.id]
        if d:
            conds.append(func.lower(func.trim(Meeting.department)) == d)
        return stmt.where(or_(*conds))
    return stmt.where(or_(Meeting.participant_ids.like(participant_token(actor.id)), Meeting.host_id == actor.id))


def can_view_meeting(actor: User, m: Meeting) -> bool:
    if m is None:
        return False
    if actor.role in ORG_WIDE or actor.role == RoleEnum.auditor:
        return True
    if m.host_id == actor.id:
        return True
    if actor.role == RoleEnum.sub_manager:
        return bool(_dept(actor.department)) and _dept(actor.department) == _dept(m.department)
    return f",{actor.id}," in (m.participant_ids or "")


async def load_meeting(db: AsyncSession, actor: User, meeting_id: str) -> Meeting:
    m = await db.get(Meeting, meeting_id)
    if m is None or not can_view_meeting(actor, m):
        raise HTTPException(status_code=404, detail="Meeting not found")
    return m


def can_manage_meeting(actor: User, m: Meeting) -> bool:
    """Supervisor-level writes (transcript edits, any review decision, minutes, finalize)."""
    if actor.role not in (RoleEnum.manager, RoleEnum.sub_manager):
        return False
    if actor.role == RoleEnum.manager or m.host_id == actor.id:
        return True
    return bool(_dept(actor.department)) and _dept(actor.department) == _dept(m.department)


def require_manage_meeting(actor: User, m: Meeting) -> None:
    deny_read_only(actor)
    if not can_manage_meeting(actor, m):
        raise HTTPException(status_code=403, detail="Only the host or a supervisor in scope can change this meeting")


def can_see_item(actor: User, m: Meeting, item: MeetingReviewItem) -> bool:
    if actor.role == RoleEnum.employee and m.host_id != actor.id:
        return item.owner_id == actor.id
    return True


def can_decide_item(actor: User, m: Meeting, item: MeetingReviewItem) -> bool:
    if actor.role in (RoleEnum.auditor, RoleEnum.admin):
        return False
    if can_manage_meeting(actor, m):
        return True
    return actor.role == RoleEnum.employee and item.owner_id == actor.id


def require_decide_item(actor: User, m: Meeting, item: MeetingReviewItem) -> None:
    deny_read_only(actor)
    if not can_see_item(actor, m, item):
        raise HTTPException(status_code=404, detail="Review item not found")
    if not can_decide_item(actor, m, item):
        raise HTTPException(status_code=403, detail="You cannot decide this review item")


def can_assign_to(actor: User, target: User | None) -> bool:
    """Who may own an accepted item: yourself, or someone you may manage (sub_manager: own department)."""
    if target is None or not target.is_active or target.role in (RoleEnum.auditor, RoleEnum.admin):
        return False
    if target.id == actor.id:
        return actor.role != RoleEnum.admin
    return can_manage_user(actor, target)
