"""
app/api/users.py
User & template management (admin + manager visibility for drift health):
GET /users, POST /users/{id}/reset-voice, DELETE /users/{id}/voice,
GET /users/{id}/drift-health, POST /users/{id}/freeze-voice, POST /users/{id}/rollback-voice/{version}
"""
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.audit import write_audit
from app.core.security.auth import (
    ensure_unique_user_identity,
    get_current_user,
    hash_password,
    release_deleted_user_identifiers,
    require_admin,
    require_manager,
    require_roles,
    require_supervisor,
    utcnow,
    validate_password_policy,
    visible_users_for_actor,
)
from app.core.security.scope import scope_users
from app.db.models import (
    Attendance,
    AudioFingerprint,
    Challenge,
    Consent,
    Embedding,
    MeetingSummary,
    MisidentificationLog,
    Notification,
    RefreshToken,
    RoleEnum,
    SpoofEvent,
    Task,
    TemplateHistory,
    User,
)
from app.db.session import get_db
from app.services.drift import get_user_drift_health, rollback_template

router = APIRouter(prefix="/users", tags=["users"])

_USERNAME_RE = re.compile(r"^[a-z0-9._-]{2,64}$")


class UserOut(BaseModel):
    id: str
    username: str
    email: str
    full_name: str
    role: str
    department: Optional[str]
    teams_id: Optional[str] = None
    is_active: bool
    voice_registered: bool
    enrollment_step: int
    voice_frozen: bool
    non_voice_method: Optional[str] = None
    last_login_at: Optional[str] = None
    streak_count: int = 0
    on_leave: bool = False
    current_mood: Optional[str] = None


class FreezeBody(BaseModel):
    frozen: bool


class UserUpdateBody(BaseModel):
    full_name: Optional[str] = None
    username: Optional[str] = None
    email: Optional[str] = None
    department: Optional[str] = None
    teams_id: Optional[str] = None
    role: Optional[str] = None
    is_active: Optional[bool] = None
    on_leave: Optional[bool] = None
    new_password: Optional[str] = None


def _mask_email(email: str) -> str:
    local, _, dom = (email or "").partition("@")
    return (local[:1] + "***@" + dom) if dom else "***"


def _user_to_out(u: User, mask_email: bool = False) -> UserOut:
    return UserOut(
        id=u.id,
        username=u.username,
        email=_mask_email(u.email) if mask_email else u.email,
        full_name=u.full_name,
        role=u.role.value,
        department=u.department,
        teams_id=getattr(u, "teams_id", None),
        is_active=u.is_active,
        voice_registered=u.voice_registered,
        enrollment_step=u.enrollment_step,
        voice_frozen=u.voice_frozen,
        non_voice_method=getattr(u, "non_voice_method", None),
        last_login_at=u.last_login_at.isoformat() if u.last_login_at else None,
        streak_count=int(getattr(u, "streak_count", 0) or 0) if getattr(u, "streak_opt_in", True) else 0,
        on_leave=bool(getattr(u, "on_leave", False)),
        current_mood=getattr(u, "current_mood", None) if getattr(u, "mood_opt_in", True) else None,
    )


@router.get("", response_model=list[UserOut])
async def list_users(
    include_inactive: bool = False,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_roles(RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor)),
):
    """Supervisors see their scope; Auditor gets a read-only, PII-minimised directory (masked email)."""
    stmt = select(User) if include_inactive else select(User).where(User.is_active == True)
    stmt = scope_users(stmt, actor)
    result = await db.execute(stmt)
    rows = visible_users_for_actor(actor, list(result.scalars().all()))
    is_auditor = actor.role == RoleEnum.auditor
    return [_user_to_out(u, mask_email=is_auditor) for u in rows]


@router.get("/me/drift-health")
async def my_drift_health(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await get_user_drift_health(db, current_user)


@router.get("/{user_id}/drift-health")
async def user_drift_health(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    u = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "User not found")
    if actor.role == RoleEnum.sub_manager and (u.department or "").lower() != (actor.department or "").lower():
        raise HTTPException(403, "Sub-manager can only view members in their own department.")
    return await get_user_drift_health(db, u)


@router.post("/{user_id}/freeze-voice")
async def freeze_voice_adaptation(
    user_id: str,
    body: FreezeBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    u = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "User not found")
    u.voice_frozen = body.frozen
    await write_audit(
        db,
        "voice_adaptation_freeze_toggled",
        actor_id=actor.id,
        target_id=user_id,
        details={"voice_frozen": body.frozen},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"user_id": user_id, "voice_frozen": u.voice_frozen}


@router.post("/{user_id}/rollback-voice/{version}")
async def rollback_user_voice(
    user_id: str,
    version: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_admin),
):
    try:
        restored = await rollback_template(db, user_id, version, actor.id)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    await db.commit()
    return {"user_id": user_id, "restored_version": restored}


@router.post("/{user_id}/reset-voice")
async def reset_voice(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_manager),
):
    u = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "User not found")
    for emb in (await db.execute(select(Embedding).where(Embedding.user_id == user_id))).scalars():
        await db.delete(emb)
    u.voice_registered = False
    u.enrollment_step = 0
    await write_audit(
        db,
        "admin_reset_voice",
        actor_id=admin.id,
        target_id=user_id,
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"detail": "Voice data cleared. User must re-enroll."}


@router.delete("/{user_id}/voice")
async def delete_voice(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """GDPR/DPDP erasure — delete all embeddings for a user."""
    u = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "User not found")
    for emb in (await db.execute(select(Embedding).where(Embedding.user_id == user_id))).scalars():
        await db.delete(emb)
    u.voice_registered = False
    u.enrollment_step = 0
    await write_audit(
        db,
        "voice_data_erased",
        actor_id=admin.id,
        target_id=user_id,
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"detail": "Voice embeddings deleted."}


async def _purge_user_dependencies(db: AsyncSession, uid: str) -> None:
    """Clear/delete all non-audit user references before hard-deleting a User row."""
    await db.execute(update(Task).where(Task.assignee_id == uid).values(assignee_id=None, accepted=False))
    await db.execute(update(Task).where(Task.created_by == uid).values(created_by=None))
    await db.execute(update(Task).where(Task.edited_by == uid).values(edited_by=None))
    await db.execute(update(Task).where(Task.checked_by == uid).values(checked_by=None))
    await db.execute(update(Attendance).where(Attendance.override_by == uid).values(override_by=None))
    await db.execute(update(MisidentificationLog).where(MisidentificationLog.submitted_by == uid).values(submitted_by=None))
    await db.execute(update(SpoofEvent).where(SpoofEvent.user_id == uid).values(user_id=None))
    await db.execute(update(AudioFingerprint).where(AudioFingerprint.user_id == uid).values(user_id=None))

    for tbl in (
        Embedding, TemplateHistory, Consent, Challenge, RefreshToken,
        Notification, Attendance, MeetingSummary,
    ):
        await db.execute(delete(tbl).where(tbl.user_id == uid))

    try:
        from app.db.models_people import (
            DeferredNotification, FocusPin, Goal, KeyResult, LeaveBalance,
            LeaveRequest, NotificationPref, TimeEntry,
        )
        goal_ids = list((await db.execute(select(Goal.id).where(Goal.owner_id == uid))).scalars().all())
        if goal_ids:
            await db.execute(delete(KeyResult).where(KeyResult.goal_id.in_(goal_ids)))
            await db.execute(delete(Goal).where(Goal.id.in_(goal_ids)))
        for tbl in (TimeEntry, LeaveRequest, LeaveBalance, NotificationPref, DeferredNotification, FocusPin):
            await db.execute(delete(tbl).where(tbl.user_id == uid))
    except ImportError:
        pass
    try:
        from app.db.models_workspace import WorkspaceWatcher
        await db.execute(delete(WorkspaceWatcher).where(WorkspaceWatcher.user_id == uid))
    except ImportError:
        pass
    try:
        from app.db.models_security import LoginEvent
        await db.execute(update(LoginEvent).where(LoginEvent.user_id == uid).values(user_id=None))
    except ImportError:
        pass


@router.delete("/{user_id}")
async def remove_user_left_office(
    user_id: str,
    request: Request,
    reason: str = "left_office",
    permanent: bool = False,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    """
    Remove/deactivate an employee or member who left the office (or permanently purge when Admin passes permanent=true).
    Managers may remove Employees & Sub-Managers; Admins may remove any non-Admin account.
    Releases username & email immediately so the same account identity can be re-created cleanly.
    """
    if user_id == actor.id:
        raise HTTPException(400, "You cannot remove your own account.")

    if permanent and actor.role != RoleEnum.admin:
        raise HTTPException(403, "Only Administrators can permanently delete accounts.")

    target = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not target or (not permanent and not target.is_active):
        raise HTTPException(404, "Active user not found.")

    if target.role == RoleEnum.admin:
        raise HTTPException(403, "Administrator accounts cannot be removed.")
    if actor.role == RoleEnum.manager and target.role not in (RoleEnum.employee, RoleEnum.sub_manager):
        raise HTTPException(403, "Managers can only remove employee or sub-manager accounts.")

    target_name = target.full_name
    target_role = target.role.value

    open_tasks = (
        await db.execute(select(Task).where(Task.assignee_id == target.id, Task.status != "Completed"))
    ).scalars().all()
    unassigned_count = 0
    for tk in open_tasks:
        tk.assignee_id = None
        tk.accepted = False
        note_prefix = f"{tk.notes} | " if tk.notes else ""
        tk.notes = f"{note_prefix}[Unassigned: {target_name} left office]"[:1000]
        unassigned_count += 1

    if permanent:
        orig_username, orig_email = target.username, target.email
        await _purge_user_dependencies(db, target.id)
        await write_audit(
            db,
            "user_permanently_deleted",
            actor_id=actor.id,
            target_id=target.id,
            details={
                "username": orig_username,
                "role": target_role,
                "reason": reason,
                "unassigned_tasks": unassigned_count,
            },
            ip_address=request.client.host if request.client else None,
        )
        await db.delete(target)
        await db.commit()
        return {
            "detail": f"Permanently deleted {target_name}.",
            "user_id": user_id,
            "deleted": True,
            "unassigned_tasks": unassigned_count,
        }

    orig_username, orig_email = release_deleted_user_identifiers(target)
    target.is_active = False
    target.deactivated_at = utcnow()
    target.voice_registered = False
    target.enrollment_step = 0
    target.on_leave = False
    target.totp_enabled = False
    target.totp_secret = None
    target.pin_hash = None
    target.non_voice_method = None
    target.teams_id = None
    target.token_version = int(getattr(target, "token_version", 1) or 1) + 1

    for tbl in (Embedding, TemplateHistory, Challenge, Notification):
        await db.execute(delete(tbl).where(tbl.user_id == target.id))
    for rt in (await db.execute(select(RefreshToken).where(RefreshToken.user_id == target.id))).scalars():
        rt.revoked = True

    await write_audit(
        db,
        "user_removed_left_office",
        actor_id=actor.id,
        target_id=target.id,
        details={
            "username": orig_username,
            "email": orig_email,
            "role": target_role,
            "reason": reason,
            "unassigned_tasks": unassigned_count,
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {
        "detail": f"Removed {target_name} ({reason}). Account removed & username/email freed.",
        "user_id": user_id,
        "is_active": False,
        "unassigned_tasks": unassigned_count,
    }


@router.patch("/{user_id}", response_model=UserOut)
async def update_user_details(
    user_id: str,
    body: UserUpdateBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    """
    Edit manager / sub-manager / employee profile & assignment details:
      - Admin: may update any account's details, role, active state, leave state, or reset password (cannot deactivate/demote self).
      - Manager: may update Employee & Sub-Manager details, department, Teams ID, leave status, password, or toggle between employee <-> sub_manager.
    """
    target = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not target:
        raise HTTPException(404, "User not found")

    if actor.role == RoleEnum.manager:
        if target.role not in (RoleEnum.employee, RoleEnum.sub_manager):
            raise HTTPException(403, "Managers can only edit employee or sub-manager details.")
        if body.is_active is not None:
            raise HTTPException(403, "Only Administrators can change account activation state.")

    changed: dict = {}

    if body.full_name is not None:
        clean_name = body.full_name.strip()
        if len(clean_name) < 2:
            raise HTTPException(422, "Full name must be at least 2 characters.")
        if clean_name != target.full_name:
            target.full_name = clean_name
            changed["full_name"] = clean_name

    if body.username is not None:
        clean_un = body.username.strip().lower()
        if not _USERNAME_RE.match(clean_un):
            raise HTTPException(422, "Username must be 2–64 lowercase letters, digits, '.', '_' or '-' (no spaces).")
        if clean_un != (target.username or "").lower():
            await ensure_unique_user_identity(db, username=clean_un, exclude_user_id=target.id)
            target.username = clean_un
            changed["username"] = clean_un

    if body.email is not None:
        clean_email = body.email.strip().lower()
        if "@" not in clean_email or len(clean_email) < 5:
            raise HTTPException(422, "Please provide a valid work email address.")
        if clean_email != (target.email or "").lower():
            await ensure_unique_user_identity(db, email=clean_email, exclude_user_id=target.id)
            target.email = clean_email
            changed["email"] = clean_email

    if body.department is not None:
        clean_dept = body.department.strip() or None
        if clean_dept != target.department:
            target.department = clean_dept
            changed["department"] = clean_dept

    if body.teams_id is not None:
        clean_tid = body.teams_id.strip() or None
        if clean_tid != getattr(target, "teams_id", None):
            target.teams_id = clean_tid
            changed["teams_id"] = clean_tid

    if body.role is not None:
        raw_role = body.role.strip().lower()
        try:
            new_role = RoleEnum(raw_role)
        except ValueError:
            raise HTTPException(422, f"Unsupported role '{body.role}'.")
        if actor.role == RoleEnum.manager and new_role not in (RoleEnum.employee, RoleEnum.sub_manager):
            raise HTTPException(403, "Managers may only assign Employee or Sub-Manager roles.")
        if target.id == actor.id and new_role != target.role:
            raise HTTPException(400, "You cannot change your own role.")
        if new_role != target.role:
            target.role = new_role
            changed["role"] = new_role.value

    if body.is_active is not None:
        if target.id == actor.id and not body.is_active:
            raise HTTPException(400, "You cannot deactivate your own account.")
        if bool(body.is_active) != bool(target.is_active):
            target.is_active = bool(body.is_active)
            if target.is_active:
                target.deactivated_at = None
            else:
                target.deactivated_at = utcnow()
                target.token_version = int(getattr(target, "token_version", 1) or 1) + 1
                release_deleted_user_identifiers(target)
            changed["is_active"] = target.is_active

    if body.on_leave is not None and bool(body.on_leave) != bool(target.on_leave):
        target.on_leave = bool(body.on_leave)
        changed["on_leave"] = target.on_leave

    if body.new_password is not None and body.new_password.strip():
        pw = body.new_password
        errs = validate_password_policy(pw, username=target.username, email=target.email)
        if errs:
            raise HTTPException(422, errs)
        target.hashed_password = hash_password(pw)
        changed["password_reset"] = True

    if changed:
        await write_audit(
            db,
            "user_details_updated",
            actor_id=actor.id,
            target_id=target.id,
            details={"fields": list(changed.keys())},
            ip_address=request.client.host if request.client else None,
        )
        await db.commit()
        await db.refresh(target)

    return _user_to_out(target)
