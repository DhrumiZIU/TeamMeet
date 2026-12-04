"""
app/api/tasks.py
TaskMeet Role-Separated Task Approval Pipeline (Draft -> Edited -> Checked -> Sent -> Accepted / Issue Raised),
Department-Scoped Sub-Manager Controls, Proof of Work, Carry-Forward Automation,
Report Feedback & Escalations, 6-Sheet + Per-Employee + Client-Ready Excel Export, and Daily/Weekly/Monthly PDF Export.
"""
import asyncio
import io
import json
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Union

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.audit import write_audit
from app.core.security.auth import (
    ensure_utc,
    require_enrolled,
    require_manager,
    require_supervisor,
    utcnow,
    visible_users_for_actor,
)
from app.core.security.uploads import attachment_response, resolve_stored, save_upload
from app.db.models import Attendance, DecisionEnum, MeetingSummary, RoleEnum, Task, User
from app.db.models_workspace import WsAttachment
from app.db.session import get_db
from app.services.meetings import settings_store
from app.services.notifications import push_notification
from app.services.summary_classifier import classify_summary_text
from app.services.pdf_export import build_taskmeet_pdf
from app.services.work_summarizer import (
    annotate_work_items_with_timing,
    apply_timing_guardrail,
    compute_variance_label,
    format_duration_label,
    rebuild_summary_sections,
    verify_proof_relevance,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])


class TaskCreate(BaseModel):
    title: str
    description: Optional[str] = None
    project: Optional[str] = "General"
    assignee_id: str
    priority: str = "Medium"
    status: str = "Pending"
    deadline: Optional[str] = None
    notes: Optional[str] = None
    complexity: str = "Medium"
    estimated_hours: float = 2.0
    as_draft: bool = False
    depends_on_id: Optional[str] = None


class TaskUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    project: Optional[str] = None
    assignee_id: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    deadline: Optional[str] = None
    notes: Optional[str] = None
    complexity: Optional[str] = None
    depends_on_id: Optional[str] = None


class EmployeeStatusPatch(BaseModel):
    status: str   # Pending | In Progress | Completed
    resolve_issue: bool = False  # True when a card is dragged out of the "Issues" column


class TaskCheckBody(BaseModel):
    checked: bool = True


class IssueBody(BaseModel):
    issue_note: str


class ProofBody(BaseModel):
    proof_of_work: str
    logged_minutes: Optional[float] = None


class BroadcastRequest(BaseModel):
    task_ids: List[str]
    manager_note: Optional[str] = None
    scheduled_send_at: Optional[str] = None
    preview_only: bool = False
    require_all_checked: bool = False
    notify_teams: bool = False


class SendToAllRequest(BaseModel):
    """`Send to All` — no explicit task_ids: the server works out who actually has work."""
    manager_note: Optional[str] = None
    preview_only: bool = False
    notify_teams: bool = True
    include_already_sent: bool = False


class SummaryUpdateBody(BaseModel):
    english_summary: Optional[str] = None
    completed_work: Optional[List[str]] = None
    pending_work: Optional[List[str]] = None
    tomorrow_plan: Optional[List[str]] = None
    blockers: Optional[List[str]] = None


class SummaryClassifyBody(BaseModel):
    text: str


class EmployeeWorkUpdateBody(BaseModel):
    task_title: Optional[str] = None
    task_status: str = "Completed"  # Completed | In Progress | Pending
    project: Optional[str] = "General"
    message: Optional[str] = None
    # The dashboard sends free text (one item per line / ";"); API clients may send lists.
    pending_work: Optional[Union[str, List[str]]] = None
    tomorrow_plan: Optional[Union[str, List[str]]] = None
    blockers: Optional[Union[str, List[str]]] = None
    logged_minutes: Optional[float] = None
    completed_work: Optional[List[str]] = None


class TemplateTaskBody(BaseModel):
    template_key: str
    assignee_id: str
    as_draft: bool = True


class FeedbackBody(BaseModel):
    comment: str
    rating: Optional[int] = None


class DirectFeedbackBody(BaseModel):
    user_id: str
    comment: str
    rating: Optional[int] = None


class EscalateBody(BaseModel):
    note: str


def _parse_deadline(dl: Optional[str]) -> Optional[datetime]:
    if not dl:
        return None
    try:
        dt = datetime.fromisoformat(dl.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(hour=19, minute=0, tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _ensure_same_dept_if_sub(actor: User, target_user: Optional[User]) -> None:
    if actor.role == RoleEnum.sub_manager:
        if not target_user or (target_user.department or "").lower() != (actor.department or "").lower():
            raise HTTPException(403, "Sub-manager access is restricted to their assigned department.")


def _task_to_dict(t: Task, users_by_id: dict) -> dict:
    assignee = users_by_id.get(t.assignee_id)
    editor = users_by_id.get(t.edited_by) if t.edited_by else None
    checker = users_by_id.get(getattr(t, "checked_by", None)) if getattr(t, "checked_by", None) else None
    dl = ensure_utc(t.deadline)
    today_date = utcnow().date()
    is_overdue = bool(dl and dl.date() < today_date and t.status != "Completed")
    wf = getattr(t, "workflow_state", None) or ("Accepted" if t.accepted else "Sent")

    exp_hours = float(getattr(t, "estimated_hours", 2.0) or 2.0)
    exp_mins = apply_timing_guardrail(exp_hours * 60.0)
    logged_raw = float(getattr(t, "logged_minutes", 0.0) or 0.0)
    is_completed = t.status == "Completed"
    done_dt = ensure_utc(t.updated_at or t.created_at or utcnow()) if is_completed else None
    act_mins = (
        apply_timing_guardrail(logged_raw if logged_raw > 0 else exp_mins, fallback_minutes=exp_mins, max_min=720.0)
        if is_completed
        else logged_raw
    )
    return {
        "id": t.id,
        "title": t.title,
        "description": t.description,
        "project": t.project or "General",
        "assignee_id": t.assignee_id,
        "assignee_name": assignee.full_name if assignee else "Unassigned",
        "assignee_username": assignee.username if assignee else "",
        "assignee_department": assignee.department if assignee else "",
        "assignee_teams_id": getattr(assignee, "teams_id", None) or (assignee.email if assignee else None),
        "task_code": getattr(t, "task_code", None) or f"TM-{str(t.id)[:4].upper()}",
        "attachments": [],
        "priority": t.priority,
        "status": t.status,
        "workflow_state": wf,
        "checked": bool(getattr(t, "checked", False)),
        "checked_by_name": checker.full_name if checker else None,
        "is_overdue": is_overdue,
        "deadline": dl.date().isoformat() if dl else today_date.isoformat(),
        "notes": t.notes or "",
        "issue_note": getattr(t, "issue_note", None) or "",
        "carry_forward_count": int(getattr(t, "carry_forward_count", 0) or 0),
        "complexity": getattr(t, "complexity", "Medium") or "Medium",
        "proof_of_work": getattr(t, "proof_of_work", None) or "",
        "proof_verified_note": getattr(t, "proof_verified_note", None) or "",
        "estimated_hours": round(exp_mins / 60.0, 2),
        "expected_minutes": int(exp_mins),
        "expected_label": format_duration_label(exp_mins),
        "logged_minutes": float(logged_raw),
        "actual_minutes": int(round(act_mins)) if act_mins > 0 else 0,
        "actual_label": format_duration_label(act_mins) if act_mins > 0 else "",
        "completed_at": done_dt.isoformat() if done_dt else None,
        "completed_label": done_dt.strftime("%b %d, %I:%M %p") if done_dt else "",
        "time_variance_label": compute_variance_label(exp_mins, act_mins) if is_completed else "",
        "depends_on_id": getattr(t, "depends_on_id", None),
        "requires_manager_approval": bool(getattr(t, "requires_manager_approval", False)),
        "manager_approved": bool(getattr(t, "manager_approved", True)),
        "scheduled_send_at": t.scheduled_send_at.isoformat() if getattr(t, "scheduled_send_at", None) else None,
        "edited_by_name": editor.full_name if editor else None,
        "accepted": t.accepted,
        "broadcast_at": t.broadcast_at.isoformat() if t.broadcast_at else None,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def _attachment_to_dict(att: WsAttachment) -> dict:
    return {"id": att.id, "name": att.original_name, "size": att.size, "kind": att.kind}


async def _add_task_attachments(db: AsyncSession, tasks: list[Task], task_dicts: list[dict]) -> None:
    if not tasks:
        return
    rows = (await db.execute(
        select(WsAttachment).where(
            WsAttachment.task_id.in_([task.id for task in tasks]),
            WsAttachment.comment_id.is_(None),
        )
    )).scalars().all()
    by_task: dict[str, list[dict]] = {}
    for row in rows:
        by_task.setdefault(row.task_id, []).append(_attachment_to_dict(row))
    for task, row in zip(tasks, task_dicts):
        row["attachments"] = by_task.get(task.id, [])


def _summary_to_dict(s: MeetingSummary, users_by_id: dict, user_tasks: Optional[list] = None) -> dict:
    u = users_by_id.get(s.user_id)
    lang_map = {"en": "English", "hi": "Hindi", "gu": "Gujarati"}
    cw = json.loads(s.completed_work or "[]")
    pw = json.loads(s.pending_work or "[]")
    tp = json.loads(s.tomorrow_plan or "[]")
    details = annotate_work_items_with_timing(cw, pw, tp, ref_dt=s.meeting_date, user_tasks=user_tasks)
    return {
        "id": s.id,
        "user_id": s.user_id,
        "employee_name": u.full_name if u else "Unknown",
        "employee_username": u.username if u else "",
        "department": u.department if u else "",
        "meeting_date": s.meeting_date.isoformat() if s.meeting_date else None,
        "source_language_code": s.source_language or "en",
        "source_language": lang_map.get(s.source_language or "en", s.source_language or "en"),
        "english_transcript": s.transcript or "",
        "english_summary": s.summary or "",
        "completed_work": cw,
        "pending_work": pw,
        "tomorrow_plan": tp,
        "completed_work_details": details["completed_work_details"],
        "pending_work_details": details["pending_work_details"],
        "tomorrow_plan_details": details["tomorrow_plan_details"],
        "blockers": json.loads(s.blockers or "[]"),
        "follow_up_questions": json.loads(getattr(s, "follow_up_questions", None) or "[]"),
        "follow_up_answer": getattr(s, "follow_up_answer", None) or "",
        "approved_by_employee": bool(getattr(s, "approved_by_employee", True)),
        "manager_comment": getattr(s, "manager_comment", None) or "",
        "manager_rating": getattr(s, "manager_rating", None),
        "escalated_to_manager": bool(getattr(s, "escalated_to_manager", False)),
        "escalation_note": getattr(s, "escalation_note", None) or "",
        "speaker_confidence": s.speaker_confidence,
        "resolution_method": s.resolution_method,
    }


# ── Employee endpoints (isolated to own tasks & hides un-sent Drafts) ─────────

@router.get("/my")
async def get_my_tasks(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    rows = (
        await db.execute(
            select(Task).where(Task.assignee_id == current_user.id).order_by(Task.created_at.desc())
        )
    ).scalars().all()
    # Module 7 safeguard: employees NEVER see manager/sub-manager drafts until Sent
    visible = [
        t for t in rows
        if (getattr(t, "workflow_state", "Sent") or "Sent") not in ("Draft", "Edited", "Checked")
    ]
    result = [_task_to_dict(t, users) for t in visible]
    await _add_task_attachments(db, visible, result)
    return result


@router.get("/my-summaries")
async def get_my_summaries(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    users = {current_user.id: current_user}
    rows = (
        await db.execute(
            select(MeetingSummary)
            .where(MeetingSummary.user_id == current_user.id)
            .order_by(MeetingSummary.meeting_date.desc())
            .limit(30)
        )
    ).scalars().all()
    my_tasks = (
        await db.execute(select(Task).where(Task.assignee_id == current_user.id).order_by(Task.created_at.desc()))
    ).scalars().all()
    return [_summary_to_dict(s, users, user_tasks=my_tasks) for s in rows]


def _split_update_lines(raw: Optional[Union[str, List[str]]]) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        raw = "\n".join(str(x) for x in raw if x is not None)
    return [x.strip(" -*\t•") for x in re.split(r"[\n;]+", raw) if x and x.strip(" -*\t•")]


@router.post("/my-update", status_code=201)
async def submit_employee_work_update(
    body: EmployeeWorkUpdateBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """
    Allow an employee to log completed/in-progress task(s) and send a work message directly
    to their Manager from their own dashboard (e.g. if they could not attend the stand-up meeting).
    """
    task_lines = _split_update_lines(body.task_title)
    clean_msg = (body.message or "").strip()
    pending_items = _split_update_lines(body.pending_work)
    tomorrow_items = _split_update_lines(body.tomorrow_plan)
    blocker_items = _split_update_lines(body.blockers)

    if not task_lines and not clean_msg:
        raise HTTPException(422, "Enter what task you worked on or a work update message for your Manager.")
    if body.task_status not in ("Pending", "In Progress", "Completed"):
        raise HTTPException(422, "task_status must be Pending, In Progress, or Completed.")

    project = (body.project or "General").strip() or "General"
    now = utcnow()
    mins = max(0.0, min(float(body.logged_minutes or 0.0), 720.0)) if body.logged_minutes else 0.0
    created_tasks: list[Task] = []
    completed_items: list[str] = []

    for title in task_lines:
        clean_title = title[:250]
        note = f"[Employee System Update] {clean_msg}"[:950] if clean_msg else "[Logged from Employee Dashboard]"
        est_h = round(mins / (60.0 * max(1, len(task_lines))), 2) if mins > 0 else 1.0
        tk = Task(
            title=clean_title,
            description=clean_msg or None,
            project=project,
            assignee_id=current_user.id,
            created_by=current_user.id,
            priority="Medium",
            status=body.task_status,
            deadline=now,
            notes=note,
            edited_by=current_user.id,
            workflow_state="Sent",
            checked=True,
            manager_approved=True,
            accepted=True,
            broadcast_at=now,
            estimated_hours=max(0.25, est_h),
            logged_minutes=(mins / len(task_lines)) if (mins > 0 and body.task_status == "Completed") else 0.0,
            resolved_at=now if body.task_status == "Completed" else None,
        )
        db.add(tk)
        created_tasks.append(tk)
        if body.task_status == "Completed":
            completed_items.append(clean_title)
        else:
            pending_items.append(clean_title)

    if not completed_items and body.task_status == "Completed" and clean_msg and not task_lines:
        completed_items.append(clean_msg[:220])

    if clean_msg and task_lines:
        summary_text = f"[{body.task_status}] {'; '.join(task_lines)} — {clean_msg}"
    elif clean_msg:
        summary_text = clean_msg
    else:
        summary_text = f"[{body.task_status}] {'; '.join(task_lines)}"

    transcript_text = "\n".join([p for p in (("; ".join(task_lines) if task_lines else ""), clean_msg) if p]).strip()
    summary_row = MeetingSummary(
        user_id=current_user.id,
        meeting_date=now,
        source_language="en",
        transcript=transcript_text,
        summary=summary_text,
        completed_work=json.dumps(completed_items),
        pending_work=json.dumps(pending_items),
        tomorrow_plan=json.dumps(tomorrow_items),
        blockers=json.dumps(blocker_items),
        speaker_confidence=100.0,
        resolution_method="manual_update",
        model_used="employee_dashboard",
        approved_by_employee=True,
    )
    db.add(summary_row)
    await db.flush()

    supervisors = (
        await db.execute(
            select(User).where(
                User.is_active == True,  # noqa: E712
                User.id != current_user.id,
                User.role.in_([RoleEnum.manager, RoleEnum.sub_manager]),
            )
        )
    ).scalars().all()
    emp_dept = (current_user.department or "").strip().lower()
    notified = 0
    for sup in supervisors:
        if sup.role == RoleEnum.sub_manager and (sup.department or "").strip().lower() != emp_dept:
            continue
        await push_notification(
            db,
            sup.id,
            f"Work Update from {current_user.full_name}",
            summary_text[:180],
            category="employee_update",
            link_section="summaries",
        )
        notified += 1

    await write_audit(
        db,
        "employee_work_update_submitted",
        actor_id=current_user.id,
        target_id=summary_row.id,
        details={"tasks_created": len(created_tasks), "status": body.task_status, "supervisors_notified": notified},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    await db.refresh(summary_row)
    for tk in created_tasks:
        await db.refresh(tk)

    users_map = {current_user.id: current_user}
    return {
        "detail": "Work update sent to your Manager!",
        "summary": _summary_to_dict(summary_row, users_map, user_tasks=created_tasks),
        "tasks": [_task_to_dict(tk, users_map) for tk in created_tasks],
        "supervisors_notified": notified,
    }


def _mark_completed_timing(t: Task) -> None:
    now = utcnow()
    t.updated_at = now
    if float(getattr(t, "logged_minutes", 0.0) or 0.0) <= 0.0:
        est_mins = float(getattr(t, "estimated_hours", 2.0) or 2.0) * 60.0
        elapsed = (now - ensure_utc(t.created_at)).total_seconds() / 60.0 if t.created_at else est_mins
        cand = elapsed if elapsed >= 1.0 else est_mins
        t.logged_minutes = apply_timing_guardrail(cand, fallback_minutes=est_mins, max_min=720.0)


@router.patch("/{task_id}/status")
async def update_my_task_status(
    task_id: str,
    body: EmployeeStatusPatch,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    if body.status not in ("Pending", "In Progress", "Completed"):
        raise HTTPException(422, "Invalid status")
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    if t.assignee_id != current_user.id and current_user.role not in (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin):
        raise HTTPException(403, "You can only update your own tasks.")
    t.status = body.status
    if body.status == "Completed":
        _mark_completed_timing(t)
    issue_resolved = False
    if (t.workflow_state or "") == "Issue Raised" and (body.resolve_issue or body.status == "Completed"):
        # Moving a task out of the Issues column (or finishing it) clears the raised issue.
        t.workflow_state = "Accepted" if t.accepted else "Sent"
        issue_resolved = True
    await write_audit(db, "task_status_updated", actor_id=current_user.id, target_id=t.id,
                      details={"status": body.status, "issue_resolved": issue_resolved},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {
        "id": t.id,
        "status": t.status,
        "workflow_state": t.workflow_state,
        "issue_resolved": issue_resolved,
        "completed_at": t.updated_at.isoformat() if t.status == "Completed" and t.updated_at else None,
    }


@router.post("/{task_id}/accept")
async def accept_task(
    task_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    if t.assignee_id != current_user.id:
        raise HTTPException(403, "Cannot acknowledge another employee's task.")
    t.accepted = True
    t.workflow_state = "Accepted"
    await write_audit(db, "task_accepted", actor_id=current_user.id, target_id=t.id,
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": t.id, "accepted": True, "workflow_state": "Accepted"}


@router.post("/{task_id}/raise-issue")
async def raise_task_issue(
    task_id: str,
    body: IssueBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    if t.assignee_id != current_user.id:
        raise HTTPException(403, "Cannot raise issue on another employee's task.")
    if not body.issue_note.strip():
        raise HTTPException(422, "Provide issue details.")
    t.issue_note = body.issue_note.strip()
    t.workflow_state = "Issue Raised"
    sups = list((await db.execute(select(User).where(User.is_active == True, User.role.in_([RoleEnum.manager, RoleEnum.sub_manager])))).scalars().all())
    for sup in sups:
        if sup.role == RoleEnum.sub_manager and (sup.department or "").lower() != (current_user.department or "").lower():
            continue
        await push_notification(
            db,
            sup.id,
            f"Issue Raised on '{t.title[:35]}'",
            f"{current_user.full_name}: {t.issue_note}",
            category="blocker_escalation",
            link_section="tasks",
        )
    await write_audit(db, "task_issue_raised", actor_id=current_user.id, target_id=t.id,
                      details={"issue_note": t.issue_note},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": t.id, "workflow_state": "Issue Raised", "issue_note": t.issue_note}


@router.patch("/{task_id}/proof")
async def attach_proof_of_work(
    task_id: str,
    body: ProofBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    if t.assignee_id != current_user.id and current_user.role not in (RoleEnum.manager, RoleEnum.admin, RoleEnum.sub_manager):
        raise HTTPException(403, "Forbidden")
    t.proof_of_work = body.proof_of_work.strip()
    t.proof_verified_note = verify_proof_relevance(t.title, t.proof_of_work)
    if body.logged_minutes is not None and body.logged_minutes >= 0:
        t.logged_minutes = float(body.logged_minutes)
    await write_audit(db, "task_proof_attached", actor_id=current_user.id, target_id=t.id,
                      details={"proof": t.proof_of_work[:80], "check": t.proof_verified_note},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": t.id, "proof_of_work": t.proof_of_work, "proof_verified_note": t.proof_verified_note, "logged_minutes": t.logged_minutes}


# ── Manager & Sub-Manager endpoints (sub_manager isolated by department) ───────

@router.get("/team")
async def get_team_members(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    all_rows = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    rows = visible_users_for_actor(actor, all_rows)
    return [
        {
            "id": u.id,
            "username": u.username,
            "full_name": u.full_name,
            "email": u.email,
            "role": u.role.value,
            "department": u.department or "General",
            "voice_registered": u.voice_registered,
            "on_leave": bool(getattr(u, "on_leave", False)),
            "streak_count": int(getattr(u, "streak_count", 0) or 0),
        }
        for u in rows
        if u.role != RoleEnum.auditor
    ]


@router.get("/all")
async def get_all_tasks(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    all_u = list((await db.execute(select(User))).scalars().all())
    scoped_u = visible_users_for_actor(actor, all_u)
    allowed_ids = {u.id for u in scoped_u}
    users = {u.id: u for u in all_u}
    rows = (await db.execute(select(Task).order_by(Task.created_at.desc()))).scalars().all()
    if actor.role == RoleEnum.sub_manager:
        rows = [t for t in rows if t.assignee_id in allowed_ids]
    result = [_task_to_dict(t, users) for t in rows]
    await _add_task_attachments(db, rows, result)
    return result


@router.get("/summaries")
async def get_all_summaries(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    all_u = list((await db.execute(select(User))).scalars().all())
    scoped_u = visible_users_for_actor(actor, all_u)
    allowed_ids = {u.id for u in scoped_u}
    users = {u.id: u for u in all_u}
    rows = (
        await db.execute(select(MeetingSummary).order_by(MeetingSummary.meeting_date.desc()).limit(100))
    ).scalars().all()
    if actor.role == RoleEnum.sub_manager:
        rows = [s for s in rows if s.user_id in allowed_ids]
    all_t = (await db.execute(select(Task).order_by(Task.created_at.desc()))).scalars().all()
    tasks_by_uid: dict[str, list] = {}
    for t in all_t:
        if t.assignee_id:
            tasks_by_uid.setdefault(t.assignee_id, []).append(t)
    return [_summary_to_dict(s, users, user_tasks=tasks_by_uid.get(s.user_id, [])) for s in rows]


@router.post("", status_code=201)
async def create_task(
    body: TaskCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    assignee = (await db.execute(select(User).where(User.id == body.assignee_id))).scalar_one_or_none()
    if not assignee:
        raise HTTPException(404, "Assignee not found")
    _ensure_same_dept_if_sub(actor, assignee)

    # High-priority approval chain rule (4.7): sub_manager High tasks require manager approval before Send All
    req_mgr_approval = bool(actor.role == RoleEnum.sub_manager and body.priority == "High")
    wf = "Draft" if body.as_draft else "Sent"

    t = Task(
        title=body.title.strip(),
        description=body.description,
        project=body.project or "General",
        assignee_id=assignee.id,
        created_by=actor.id,
        priority=body.priority,
        status=body.status,
        deadline=_parse_deadline(body.deadline) or utcnow(),
        notes=body.notes,
        edited_by=actor.id,
        workflow_state=wf,
        checked=False,
        complexity=body.complexity,
        estimated_hours=body.estimated_hours,
        depends_on_id=body.depends_on_id,
        requires_manager_approval=req_mgr_approval,
        manager_approved=not req_mgr_approval,
        broadcast_at=None if body.as_draft else utcnow(),
    )
    db.add(t)
    await db.flush()
    if not body.as_draft:
        await push_notification(
            db,
            assignee.id,
            f"New Task Assigned: {t.title[:40]}",
            f"{actor.full_name} assigned you a {t.priority} priority task in {t.project}.",
            category="task_sent",
            link_section="tasks",
        )
    await write_audit(db, "task_created_by_manager", actor_id=actor.id, target_id=t.id,
                      details={"assignee": assignee.username, "title": t.title, "workflow_state": wf},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    return _task_to_dict(t, users)


@router.post("/{task_id}/attachments", status_code=201)
async def upload_task_attachment(
    task_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    task = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not task:
        raise HTTPException(404, "Task not found")
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    _ensure_same_dept_if_sub(actor, users.get(task.assignee_id))
    stored = await save_upload(file, "attachments")
    attachment = WsAttachment(
        task_id=task.id,
        uploader_id=actor.id,
        stored_name=stored.stored_name,
        original_name=stored.original_name,
        size=stored.size,
        sha256=stored.sha256,
        kind=stored.kind,
    )
    db.add(attachment)
    try:
        await db.commit()
    except Exception:
        stored.path.unlink(missing_ok=True)
        raise
    return _attachment_to_dict(attachment)


@router.get("/attachments/{attachment_id}")
async def download_task_attachment(
    attachment_id: str,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_enrolled),
):
    attachment = (await db.execute(
        select(WsAttachment).where(
            WsAttachment.id == attachment_id,
            WsAttachment.comment_id.is_(None),
        )
    )).scalar_one_or_none()
    if not attachment:
        raise HTTPException(404, "Attachment not found")
    task = (await db.execute(select(Task).where(Task.id == attachment.task_id))).scalar_one_or_none()
    if not task:
        raise HTTPException(404, "Task not found")
    if actor.role == RoleEnum.employee:
        if task.assignee_id != actor.id:
            raise HTTPException(403, "You can only access attachments for your own tasks.")
    elif actor.role == RoleEnum.sub_manager:
        users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
        _ensure_same_dept_if_sub(actor, users.get(task.assignee_id))
    elif actor.role not in (RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor):
        raise HTTPException(403, "You cannot access this task attachment.")
    return attachment_response(resolve_stored("attachments", attachment.stored_name), attachment.original_name)


@router.patch("/{task_id}")
async def edit_task(
    task_id: str,
    body: TaskUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    _ensure_same_dept_if_sub(actor, users.get(t.assignee_id))

    old_assignee_id = t.assignee_id
    reassigned = False

    if body.title is not None:
        t.title = body.title.strip()
    if body.description is not None:
        t.description = body.description
    if body.project is not None:
        t.project = body.project
    if body.assignee_id is not None:
        new_u = users.get(body.assignee_id)
        _ensure_same_dept_if_sub(actor, new_u)
        if body.assignee_id != old_assignee_id:
            reassigned = True
            t.accepted = False
        t.assignee_id = body.assignee_id
    if body.priority is not None:
        t.priority = body.priority
    if body.status is not None:
        t.status = body.status
        if body.status == "Completed":
            _mark_completed_timing(t)
    if body.deadline is not None:
        t.deadline = _parse_deadline(body.deadline) or t.deadline
    if body.notes is not None:
        t.notes = body.notes
    if body.complexity is not None:
        t.complexity = body.complexity
    if body.depends_on_id is not None:
        t.depends_on_id = body.depends_on_id or None

    t.edited_by = actor.id
    if reassigned and getattr(t, "workflow_state", "Sent") == "Draft":
        t.workflow_state = "Sent"
        t.broadcast_at = utcnow()
    elif getattr(t, "workflow_state", "Sent") == "Draft":
        t.workflow_state = "Edited"

    if reassigned and t.assignee_id:
        await push_notification(
            db,
            t.assignee_id,
            f"New Task Swiped/Assigned: {t.title[:36]}",
            f"{actor.full_name} reassigned '{t.title}' ({t.priority} priority) to you. Open Tasks to Accept.",
            category="task_sent",
            link_section="tasks",
        )
    elif getattr(t, "workflow_state", "Sent") in ("Sent", "Accepted") and t.assignee_id:
        await push_notification(
            db,
            t.assignee_id,
            f"Task Updated: {t.title[:40]}",
            f"{actor.full_name} updated priority/details on your assigned task.",
            category="task_edited",
            link_section="tasks",
        )

    await write_audit(db, "task_reassigned_swiped" if reassigned else "task_edited_by_manager", actor_id=actor.id, target_id=t.id,
                      details={"reassigned": reassigned, "assignee_id": t.assignee_id},
                      ip_address=request.client.host if request.client else None)
    await db.commit()

    out = _task_to_dict(t, users)
    target_u = users.get(t.assignee_id)
    target_tid = (getattr(target_u, "teams_id", None) or (target_u.email if target_u else None)) if target_u else None
    teams_chat_url = None
    teams_webhook_sent = False
    try:
        from app.config.settings import get_config
        from app.core.security.crypto import open_secret
        from app.services.teams_webhook import build_teams_chat_link, send_teams_message
        integ = get_config().get("integrations", {})
        webhook_url = open_secret(integ.get("teams_webhook_url", "")) or ""
        msg_txt = f"{'New Task Assigned' if reassigned else 'Task Updated'}: {t.title} (Priority: {t.priority}, Project: {t.project or 'General'}) — Assigned by {actor.full_name}."
        teams_chat_url = build_teams_chat_link(target_tid, msg_txt)
        is_live_task = getattr(t, "workflow_state", "Sent") in ("Sent", "Accepted")
        if webhook_url and (reassigned or is_live_task or integ.get("teams_auto_broadcast")):
            teams_webhook_sent, _ = send_teams_message(
                webhook_url,
                title=f"{'Task Reassigned' if reassigned else 'Task Updated'} — {target_u.full_name if target_u else 'Team'}",
                text=msg_txt,
                recipient_teams_id=target_tid,
            )
    except Exception:
        pass
    out["reassigned"] = reassigned
    out["teams_chat_url"] = teams_chat_url
    out["teams_webhook_sent"] = teams_webhook_sent
    return out


@router.post("/{task_id}/check")
async def check_task_for_send(
    task_id: str,
    body: TaskCheckBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Module 7: Tick a task Checked before Send All unlocks."""
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    _ensure_same_dept_if_sub(actor, users.get(t.assignee_id))
    t.checked = body.checked
    if body.checked:
        t.checked_by = actor.id
        t.checked_at = utcnow()
        if getattr(t, "workflow_state", "Draft") in ("Draft", "Edited"):
            t.workflow_state = "Checked"
    else:
        if getattr(t, "workflow_state", "Checked") == "Checked":
            t.workflow_state = "Edited"
    await write_audit(db, "task_checked_toggled", actor_id=actor.id, target_id=t.id,
                      details={"checked": body.checked},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": t.id, "checked": t.checked, "workflow_state": t.workflow_state}


@router.post("/{task_id}/approve")
async def approve_high_priority_task(
    task_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    manager: User = Depends(require_manager),
):
    """Main Manager approves high-priority tasks escalated/created by a Sub-Manager."""
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    t.manager_approved = True
    await write_audit(db, "high_priority_task_approved", actor_id=manager.id, target_id=t.id,
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": t.id, "manager_approved": True}


@router.delete("/completed/cleanup")
async def cleanup_completed_tasks(
    request: Request,
    older_than_days: int = Query(7, ge=0, le=365),
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Delete Completed tasks older than N days (default 7 days) within supervisor scope."""
    cutoff = utcnow() - timedelta(days=older_than_days)
    all_u = list((await db.execute(select(User))).scalars().all())
    vis_ids = {u.id for u in visible_users_for_actor(actor, all_u)}
    rows = list((await db.execute(select(Task).where(Task.status == "Completed"))).scalars().all())
    deleted = 0
    remaining = 0
    for t in rows:
        if t.assignee_id not in vis_ids:
            continue
        ref_dt = ensure_utc(getattr(t, "completed_at", None) or t.updated_at or t.created_at)
        if older_than_days == 0 or (ref_dt and ref_dt <= cutoff):
            await db.delete(t)
            deleted += 1
        else:
            remaining += 1
    await write_audit(
        db,
        "completed_tasks_cleanup",
        actor_id=actor.id,
        details={"older_than_days": older_than_days, "deleted_count": deleted},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"deleted_count": deleted, "remaining_completed": remaining, "older_than_days": older_than_days}


@router.delete("/my/completed")
async def cleanup_my_completed_tasks(
    request: Request,
    older_than_days: int = Query(7, ge=0, le=365),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """Delete the current user's Completed tasks older than N days (default 7 days)."""
    cutoff = utcnow() - timedelta(days=older_than_days)
    rows = list(
        (await db.execute(select(Task).where(Task.assignee_id == current_user.id, Task.status == "Completed")))
        .scalars()
        .all()
    )
    deleted = 0
    remaining = 0
    for t in rows:
        ref_dt = ensure_utc(getattr(t, "completed_at", None) or t.updated_at or t.created_at)
        if older_than_days == 0 or (ref_dt and ref_dt <= cutoff):
            await db.delete(t)
            deleted += 1
        else:
            remaining += 1
    await write_audit(
        db,
        "my_completed_tasks_cleanup",
        actor_id=current_user.id,
        details={"older_than_days": older_than_days, "deleted_count": deleted},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"deleted_count": deleted, "remaining_completed": remaining, "older_than_days": older_than_days}


@router.delete("/my/{task_id}")
async def delete_my_completed_task(
    task_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """Allow an employee to delete their own Completed task."""
    t = (await db.execute(select(Task).where(Task.id == task_id, Task.assignee_id == current_user.id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    if t.status != "Completed":
        raise HTTPException(400, "Only completed tasks can be deleted by employee")
    await db.delete(t)
    await write_audit(
        db,
        "employee_deleted_completed_task",
        actor_id=current_user.id,
        target_id=task_id,
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"detail": "Completed task deleted"}


@router.delete("/{task_id}")
async def delete_task(
    task_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    t = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "Task not found")
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    _ensure_same_dept_if_sub(actor, users.get(t.assignee_id))
    await db.delete(t)
    await write_audit(db, "task_deleted_by_manager", actor_id=actor.id, target_id=task_id,
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"detail": "Task deleted"}


@router.post("/broadcast")
async def broadcast_tasks(
    body: BroadcastRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """
    Module 7 Send All / Broadcast:
    - Supports `preview_only=true` (per-employee preview summary)
    - Supports `require_all_checked=true` (strictly blocks if any selected/draft task isn't ticked Checked)
    - Supports `scheduled_send_at` (Send Later)
    - Notifies assignees & marks workflow_state='Sent'
    """
    if not body.task_ids:
        raise HTTPException(400, "Select at least one checked task to broadcast.")
    all_u = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    rows = list((await db.execute(select(Task).where(Task.id.in_(body.task_ids)))).scalars().all())
    for t in rows:
        _ensure_same_dept_if_sub(actor, all_u.get(t.assignee_id))
        if getattr(t, "requires_manager_approval", False) and not getattr(t, "manager_approved", True):
            raise HTTPException(409, f"Task '{t.title}' requires Main Manager approval before broadcast.")
        if body.require_all_checked and not getattr(t, "checked", False):
            raise HTTPException(409, f"All tasks must be ticked Checked before Send All ('{t.title}' is unchecked).")

    # Per-employee preview
    per_emp: dict[str, dict] = {}
    for t in rows:
        u = all_u.get(t.assignee_id)
        k = t.assignee_id or "unassigned"
        if k not in per_emp:
            per_emp[k] = {"assignee_name": u.full_name if u else "Unassigned", "tasks": []}
        per_emp[k]["tasks"].append({"id": t.id, "title": t.title, "priority": t.priority})

    if body.preview_only:
        return {"preview": True, "total_tasks": len(rows), "per_employee": list(per_emp.values())}

    sched_dt = _parse_deadline(body.scheduled_send_at) if body.scheduled_send_at else None
    now = utcnow()
    if sched_dt and ensure_utc(sched_dt) > now:
        for t in rows:
            t.checked = True
            t.scheduled_send_at = sched_dt
            t.workflow_state = "Checked"
            if body.manager_note:
                t.notes = f"{t.notes} | Scheduled Note: {body.manager_note}".strip(" |")
        await db.commit()
        return {"broadcast_count": 0, "scheduled_count": len(rows), "scheduled_send_at": sched_dt.isoformat(), "per_employee": list(per_emp.values())}

    for t in rows:
        t.checked = True
        t.checked_by = actor.id
        t.checked_at = now
        t.workflow_state = "Sent"
        t.broadcast_at = now
        if body.manager_note:
            t.notes = f"{t.notes} | Note: {body.manager_note}".strip(" |")
        if t.assignee_id:
            await push_notification(
                db,
                t.assignee_id,
                f"Task Assigned: {t.title[:38]}",
                f"From {actor.full_name} ({t.priority} priority): Open Tasks to Accept or Raise Issue.",
                category="task_sent",
                link_section="tasks",
            )
    await write_audit(db, "tasks_broadcast", actor_id=actor.id,
                      details={"count": len(rows), "note": body.manager_note},
                      ip_address=request.client.host if request.client else None)
    await db.commit()

    teams_sent = False
    teams_chat_links = []
    try:
        from app.config.settings import get_config
        from app.core.security.crypto import open_secret
        from app.services.teams_webhook import build_teams_chat_link, send_teams_message
        integ = get_config().get("integrations", {})
        webhook_url = open_secret(integ.get("teams_webhook_url", "")) or ""
        for uid, emp_info in per_emp.items():
            emp_u = all_u.get(uid)
            emp_tid = (getattr(emp_u, "teams_id", None) or (emp_u.email if emp_u else None)) if emp_u else None
            msg = f"Hi {emp_info['assignee_name']}, {len(emp_info['tasks'])} task(s) assigned by {actor.full_name}:\n" + "\n".join(
                f"- {ti['title']} ({ti['priority']})" for ti in emp_info["tasks"]
            )
            link = build_teams_chat_link(emp_tid, msg)
            if link:
                teams_chat_links.append({"assignee_name": emp_info["assignee_name"], "teams_id": emp_tid, "chat_url": link})
            if (body.notify_teams or integ.get("teams_auto_broadcast")) and webhook_url:
                ok_w, _ = send_teams_message(
                    webhook_url,
                    title=f"Tasks Assigned — {emp_info['assignee_name']}",
                    text=msg,
                    recipient_teams_id=emp_tid,
                )
                teams_sent = teams_sent or ok_w
    except Exception:
        pass

    return {
        "broadcast_count": len(rows),
        "broadcast_at": now.isoformat(),
        "per_employee": list(per_emp.values()),
        "teams_sent": teams_sent,
        "teams_chat_links": teams_chat_links,
    }


@router.post("/send-to-all")
async def send_tasks_to_all(
    body: SendToAllRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """
    `Send to All` for Admin / Manager / Sub-Manager.

    Unlike /tasks/broadcast, the caller sends no task_ids: the server collects every
    open task in the actor's scope, groups them by assignee, and messages only the
    members who actually have work. A member with nothing assigned is skipped and
    reported in `skipped`, so a 5-person team where 3 have tasks gets 3 messages.
    When every member has work, everyone is messaged.
    """
    all_users = (await db.execute(select(User))).scalars().all()
    in_scope = visible_users_for_actor(actor, list(all_users))
    # Team members are the people who can be assigned work.
    members = [
        u for u in in_scope
        if getattr(u, "is_active", True) and u.role in (RoleEnum.employee, RoleEnum.sub_manager) and u.id != actor.id
    ]
    members_by_id = {u.id: u for u in members}
    all_by_id = {u.id: u for u in all_users}
    if not members:
        raise HTTPException(400, "No active team members to send tasks to.")

    rows = list((await db.execute(select(Task))).scalars().all())
    pending = [
        t for t in rows
        if t.assignee_id in members_by_id
        and t.status != "Completed"
        and (body.include_already_sent or not getattr(t, "broadcast_at", None))
        and not (getattr(t, "requires_manager_approval", False) and not getattr(t, "manager_approved", True))
    ]

    # Group by assignee: this is what decides who gets a message.
    per_emp: dict[str, dict] = {}
    for t in pending:
        u = members_by_id.get(t.assignee_id)
        per_emp.setdefault(t.assignee_id, {
            "user_id": t.assignee_id,
            "assignee_name": u.full_name if u else "Unassigned",
            "teams_id": (getattr(u, "teams_id", None) or (u.email if u else None)) if u else None,
            "tasks": [],
        })
        per_emp[t.assignee_id]["tasks"].append({"id": t.id, "title": t.title, "priority": t.priority})

    recipients = list(per_emp.values())
    skipped = [
        {"user_id": u.id, "assignee_name": u.full_name, "reason": "No pending tasks assigned"}
        for u in members if u.id not in per_emp
    ]

    summary = {
        "total_members": len(members),
        "recipients_count": len(recipients),
        "skipped_count": len(skipped),
        "task_count": len(pending),
        "all_members_have_tasks": len(skipped) == 0,
        "recipients": recipients,
        "skipped": skipped,
    }

    if body.preview_only:
        return {"preview": True, **summary}

    if not recipients:
        return {"preview": False, "sent_count": 0, "teams_sent": False, "teams_chat_links": [],
                "detail": "No member has pending tasks — nothing was sent.", **summary}

    now = utcnow()
    for t in pending:
        t.checked = True
        t.checked_by = actor.id
        t.checked_at = now
        t.workflow_state = "Sent"
        t.broadcast_at = now
        if body.manager_note:
            t.notes = f"{t.notes} | Note: {body.manager_note}".strip(" |")

    # In-app notification: only the members who have work.
    for info in recipients:
        n = len(info["tasks"])
        await push_notification(
            db,
            info["user_id"],
            f"{n} Task{'s' if n != 1 else ''} Assigned to You",
            f"From {actor.full_name}: " + ", ".join(ti["title"][:40] for ti in info["tasks"][:4])
            + (f" (+{n - 4} more)" if n > 4 else "") + ". Open Tasks to Accept or Raise Issue.",
            category="task_sent",
            link_section="tasks",
        )

    await write_audit(
        db, "tasks_send_to_all", actor_id=actor.id,
        details={
            "task_count": len(pending),
            "recipients": len(recipients),
            "skipped": len(skipped),
            "note": body.manager_note,
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    teams_sent = False
    teams_chat_links = []
    teams_errors = []
    try:
        from app.config.settings import get_config
        from app.core.security.crypto import open_secret
        from app.services.teams_webhook import build_teams_chat_link, send_teams_message
        integ = get_config().get("integrations", {})
        webhook_url = open_secret(integ.get("teams_webhook_url", "")) or ""
        for info in recipients:
            msg = (
                f"Hi {info['assignee_name']}, you have {len(info['tasks'])} task(s) "
                f"from {actor.full_name}:\n"
                + "\n".join(f"- {ti['title']} ({ti['priority']})" for ti in info["tasks"])
                + (f"\n\nNote: {body.manager_note}" if body.manager_note else "")
            )
            link = build_teams_chat_link(info["teams_id"], msg)
            if link:
                teams_chat_links.append({
                    "assignee_name": info["assignee_name"],
                    "teams_id": info["teams_id"],
                    "chat_url": link,
                })
            if body.notify_teams and webhook_url:
                ok_w, detail = send_teams_message(
                    webhook_url,
                    title=f"Tasks Assigned — {info['assignee_name']}",
                    text=msg,
                    recipient_teams_id=info["teams_id"],
                )
                teams_sent = teams_sent or ok_w
                if not ok_w:
                    teams_errors.append({"assignee_name": info["assignee_name"], "detail": detail})
    except Exception as exc:  # Teams must never block the in-app send
        teams_errors.append({"assignee_name": "*", "detail": str(exc)})

    return {
        "preview": False,
        "sent_count": len(pending),
        "sent_at": now.isoformat(),
        "teams_sent": teams_sent,
        "teams_chat_links": teams_chat_links,
        "teams_errors": teams_errors,
        **summary,
    }


@router.post("/carry-forward")
async def carry_forward_pending_tasks(
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Section 3.1 & 4.2: Carry forward overdue pending tasks to tomorrow and notify assignees."""
    all_u = list((await db.execute(select(User))).scalars().all())
    allowed = {u.id for u in visible_users_for_actor(actor, all_u)}
    today = utcnow().date()
    tomorrow_dt = utcnow() + timedelta(days=1)

    rows = list((await db.execute(select(Task).where(Task.status != "Completed"))).scalars().all())
    carried = 0
    for t in rows:
        if actor.role == RoleEnum.sub_manager and t.assignee_id not in allowed:
            continue
        dl = ensure_utc(t.deadline)
        if dl and dl.date() < today:
            t.carry_forward_count = int(getattr(t, "carry_forward_count", 0) or 0) + 1
            t.deadline = tomorrow_dt
            t.notes = f"{t.notes or ''} | Carried forward (x{t.carry_forward_count})".strip(" |")
            carried += 1
            if t.assignee_id:
                await push_notification(
                    db,
                    t.assignee_id,
                    f"Carried Forward: {t.title[:35]}",
                    f"Moved to tomorrow's plan (carry-forward #{t.carry_forward_count}). Please update status.",
                    category="carry_forward",
                    link_section="tasks",
                )
    await write_audit(db, "tasks_carried_forward", actor_id=actor.id, details={"count": carried},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"carried_forward_count": carried}


@router.post("/from-template", status_code=201)
async def create_task_from_template(
    body: TemplateTaskBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Module 7 Idea: One-click repeating task templates (QA cycle, weekly report, security audit)."""
    templates = {
        "qa_cycle": ("Run Weekly QA Regression Suite", "QA & Release", "High", "Verify all core voice, attendance, and task flows."),
        "weekly_report": ("Compile Weekly Department Productivity Report", "Reporting", "Medium", "Review completed vs pending tasks and export Excel/PDF."),
        "security_audit": ("Verify Hash-Chained Audit Log & Retention Cleanup", "Security", "High", "Run /audit-log/verify and check spoofing alerts."),
    }
    tpl = templates.get(body.template_key)
    if not tpl:
        raise HTTPException(422, f"Unknown template_key. Choose from {list(templates.keys())}")
    assignee = (await db.execute(select(User).where(User.id == body.assignee_id))).scalar_one_or_none()
    if not assignee:
        raise HTTPException(404, "Assignee not found")
    _ensure_same_dept_if_sub(actor, assignee)

    title, proj, prio, note = tpl
    t = Task(
        title=title,
        project=proj,
        assignee_id=assignee.id,
        created_by=actor.id,
        priority=prio,
        status="Pending",
        deadline=utcnow() + timedelta(days=1),
        notes=note,
        workflow_state="Draft" if body.as_draft else "Sent",
        checked=False,
        broadcast_at=None if body.as_draft else utcnow(),
    )
    db.add(t)
    await db.flush()
    await write_audit(db, "task_created_from_template", actor_id=actor.id, target_id=t.id,
                      details={"template": body.template_key},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    return _task_to_dict(t, users)


@router.post("/feedback/direct", status_code=201)
async def give_direct_feedback(
    body: DirectFeedbackBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Manager / Sub-Manager gives feedback to a team member without needing an existing daily report.
    Stored as a feedback entry in Daily Reports & Feedback so both sides see it (and it can be deleted)."""
    comment = (body.comment or "").strip()
    if not comment:
        raise HTTPException(422, "Write some feedback first.")
    emp = (await db.execute(select(User).where(User.id == body.user_id, User.is_active == True))).scalar_one_or_none()  # noqa: E712
    if not emp:
        raise HTTPException(404, "Team member not found")
    if emp.id == actor.id:
        raise HTTPException(422, "You cannot give feedback to yourself.")
    _ensure_same_dept_if_sub(actor, emp)
    rating = body.rating if (body.rating is not None and 1 <= body.rating <= 5) else None
    s = MeetingSummary(
        user_id=emp.id,
        summary="Supervisor feedback",
        resolution_method="manager_feedback",
        approved_by_employee=True,
        completed_work="[]",
        pending_work="[]",
        tomorrow_plan="[]",
        blockers="[]",
        manager_comment=f"[{actor.full_name}]: {comment}",
        manager_rating=rating,
    )
    db.add(s)
    await db.flush()
    await push_notification(
        db,
        emp.id,
        f"Feedback from {actor.full_name}",
        comment,
        category="report_feedback",
        link_section="summaries",
    )
    await write_audit(db, "direct_feedback_added", actor_id=actor.id, target_id=emp.id,
                      details={"summary_id": s.id, "rating": rating},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": s.id, "user_id": emp.id, "manager_comment": s.manager_comment, "manager_rating": rating}


@router.post("/summaries/{summary_id}/feedback")
async def comment_on_daily_report(
    summary_id: str,
    body: FeedbackBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Module 4 & 5: Manager or Sub-Manager leaves feedback comment & optional 1-5 quality rating on an employee report."""
    s = (await db.execute(select(MeetingSummary).where(MeetingSummary.id == summary_id))).scalar_one_or_none()
    if not s:
        raise HTTPException(404, "Report not found")
    emp = (await db.execute(select(User).where(User.id == s.user_id))).scalar_one_or_none()
    _ensure_same_dept_if_sub(actor, emp)
    s.manager_comment = f"[{actor.full_name}]: {body.comment.strip()}"
    if body.rating is not None and 1 <= body.rating <= 5:
        s.manager_rating = body.rating
    await push_notification(
        db,
        s.user_id,
        f"Supervisor Feedback from {actor.full_name}",
        body.comment.strip(),
        category="report_feedback",
        link_section="summaries",
    )
    await write_audit(db, "report_feedback_added", actor_id=actor.id, target_id=s.id,
                      details={"rating": s.manager_rating},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": s.id, "manager_comment": s.manager_comment, "manager_rating": s.manager_rating}


async def _classify_summary(db: AsyncSession, text: str) -> dict:
    """Auto-sort summary text into work lists. The local LLM is used only when the admin enabled it."""
    try:
        llm_on = settings_store.llm_enabled_effective(await settings_store.get_admin_settings(db))
    except Exception:
        llm_on = False
    return await asyncio.to_thread(classify_summary_text, text, llm_on)


@router.post("/summaries/classify")
async def classify_daily_report_text(
    body: SummaryClassifyBody,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    """Preview how summary text would be sorted into Completed / Pending / Tomorrow / Blockers (nothing is saved)."""
    if len(body.text or "") > 20000:
        raise HTTPException(413, "Summary text is too long.")
    return await _classify_summary(db, body.text or "")


@router.patch("/summaries/{summary_id}")
async def update_daily_report_by_supervisor(
    summary_id: str,
    body: SummaryUpdateBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    """
    Manager-only summary editing (preserves approval state) and notifies the employee.

    The summary text and the Completed / Pending / Tomorrow / Blockers lists are kept in sync:
    - lists sent explicitly always win;
    - lists not sent are re-derived from the edited text: labelled sections ("Completed: ...",
      "Pending work: ...") are parsed exactly; free-form text is auto-sorted (local LLM with
      guardrails when enabled, otherwise rules);
    - when lists change but the text was not edited, the labelled sections of the text are rewritten.
    """
    s = (await db.execute(select(MeetingSummary).where(MeetingSummary.id == summary_id))).scalar_one_or_none()
    if not s:
        raise HTTPException(404, "Report not found")

    def _clean(items: Optional[List[str]]) -> Optional[List[str]]:
        return None if items is None else [str(x).strip() for x in items if str(x).strip()]

    lists = {
        "completed_work": _clean(body.completed_work),
        "pending_work": _clean(body.pending_work),
        "tomorrow_plan": _clean(body.tomorrow_plan),
        "blockers": _clean(body.blockers),
    }
    text_edited = body.english_summary is not None and body.english_summary.strip() != (s.summary or "").strip()
    if body.english_summary is not None:
        s.summary = body.english_summary.strip()

    if text_edited and any(v is None for v in lists.values()):
        auto = await _classify_summary(db, s.summary)
        # Labelled text is authoritative (a removed section → empty list). Free-form text only
        # replaces the lists when it actually mentions work, so "Great day overall" keeps them.
        if auto["source"] == "labels" or any(auto[k] for k in lists):
            for key in lists:
                if lists[key] is None:
                    lists[key] = auto[key]

    for key, val in lists.items():
        if val is not None:
            setattr(s, key, json.dumps(val))

    if not text_edited and any(v is not None for v in lists.values()):
        s.summary = rebuild_summary_sections(
            s.summary or "",
            json.loads(s.completed_work or "[]"),
            json.loads(s.pending_work or "[]"),
            json.loads(s.tomorrow_plan or "[]"),
            json.loads(s.blockers or "[]"),
        )
    await push_notification(
        db,
        s.user_id,
        f"Stand-Up Summary Updated by {actor.full_name}",
        (s.summary or "")[:160],
        category="report_edited",
        link_section="summaries",
    )
    await write_audit(
        db,
        "summary_edited_by_supervisor",
        actor_id=actor.id,
        target_id=s.id,
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    await db.refresh(s)
    emp = (await db.execute(select(User).where(User.id == s.user_id))).scalar_one_or_none()
    emp_tasks = (await db.execute(select(Task).where(Task.assignee_id == s.user_id))).scalars().all()
    return _summary_to_dict(s, {emp.id: emp} if emp else {}, user_tasks=emp_tasks)


@router.delete("/summaries/{summary_id}/feedback")
async def delete_daily_report_feedback(
    summary_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Clear supervisor feedback comment and rating from a daily stand-up report."""
    s = (await db.execute(select(MeetingSummary).where(MeetingSummary.id == summary_id))).scalar_one_or_none()
    if not s:
        raise HTTPException(404, "Report not found")
    emp = (await db.execute(select(User).where(User.id == s.user_id))).scalar_one_or_none()
    _ensure_same_dept_if_sub(actor, emp)
    s.manager_comment = None
    s.manager_rating = None
    await write_audit(
        db,
        "report_feedback_deleted",
        actor_id=actor.id,
        target_id=s.id,
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"id": s.id, "detail": "Supervisor feedback deleted."}


@router.delete("/summaries/{summary_id}")
async def delete_daily_report(
    summary_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Delete a daily stand-up summary (Manager or Admin). Sub-Managers may only delete
    general feedback entries for their own department."""
    s = (await db.execute(select(MeetingSummary).where(MeetingSummary.id == summary_id))).scalar_one_or_none()
    if not s:
        raise HTTPException(404, "Report not found")
    if actor.role not in (RoleEnum.manager, RoleEnum.admin):
        if s.resolution_method != "manager_feedback":
            raise HTTPException(403, "Only Managers can delete daily reports.")
        emp = (await db.execute(select(User).where(User.id == s.user_id))).scalar_one_or_none()
        _ensure_same_dept_if_sub(actor, emp)
    await write_audit(
        db,
        "summary_deleted",
        actor_id=actor.id,
        target_id=s.id,
        details={"employee_id": s.user_id},
        ip_address=request.client.host if request.client else None,
    )
    await db.delete(s)
    await db.commit()
    return {"id": summary_id, "detail": "Daily report deleted."}


@router.post("/summaries/{summary_id}/escalate")
async def escalate_report_to_manager(
    summary_id: str,
    body: EscalateBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Module 5: Sub-Manager escalates important report issues/blockers to Main Manager."""
    s = (await db.execute(select(MeetingSummary).where(MeetingSummary.id == summary_id))).scalar_one_or_none()
    if not s:
        raise HTTPException(404, "Report not found")
    emp = (await db.execute(select(User).where(User.id == s.user_id))).scalar_one_or_none()
    _ensure_same_dept_if_sub(actor, emp)
    s.escalated_to_manager = True
    s.escalation_note = f"Escalated by {actor.full_name}: {body.note.strip()}"
    managers = list((await db.execute(select(User).where(User.is_active == True, User.role.in_([RoleEnum.manager, RoleEnum.admin])))).scalars().all())
    for m in managers:
        await push_notification(
            db,
            m.id,
            f"Escalation: {emp.full_name if emp else 'Employee'} Report",
            s.escalation_note,
            category="blocker_escalation",
            link_section="summaries",
        )
    await write_audit(db, "report_escalated_to_manager", actor_id=actor.id, target_id=s.id,
                      details={"note": body.note},
                      ip_address=request.client.host if request.client else None)
    await db.commit()
    return {"id": s.id, "escalated_to_manager": True, "escalation_note": s.escalation_note}


# ── Module 6: 6-Sheet + Per-Employee + Client-Ready Excel & PDF Exports ──────

@router.get("/export-excel")
async def export_team_excel(
    client_ready: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """
    Export TaskMeet Excel Workbook:
    - Standard mode: all 6 spec sheets (Daily Report, Task Tracker, Performance,
      Attendance, Weekly Report, Monthly Report) PLUS per-employee tabs.
    - Client-ready mode (?client_ready=true): external-facing project deliverables with
      internal blocker/mood/audit data removed.
    """
    all_u = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    users = [u for u in visible_users_for_actor(actor, all_u) if u.role != RoleEnum.auditor]
    users_by_id = {u.id: u for u in users}
    allowed_ids = set(users_by_id.keys())

    all_tasks = [t for t in (await db.execute(select(Task).order_by(Task.created_at.desc()))).scalars().all() if t.assignee_id in allowed_ids]
    all_summaries = [s for s in (await db.execute(select(MeetingSummary).order_by(MeetingSummary.meeting_date.desc()))).scalars().all() if s.user_id in allowed_ids]
    all_att = [a for a in (await db.execute(select(Attendance).order_by(Attendance.timestamp.desc()))).scalars().all() if a.user_id in allowed_ids]

    wb = Workbook()
    header_fill = PatternFill(start_color="1C1917", end_color="1C1917", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    def _style_headers(ws, widths: list[int]):
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center")
        for idx, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = w

    if client_ready:
        ws_client = wb.active
        ws_client.title = "Client Project Status"
        ws_client.append(["Project", "Deliverable", "Milestone Status", "Target Date"])
        for t in all_tasks:
            td = _task_to_dict(t, users_by_id)
            ws_client.append([td["project"], td["title"], td["status"], td["deadline"]])
        _style_headers(ws_client, [22, 42, 16, 14])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="TaskMeet_Client_Status_Report.xlsx"'},
        )

    now = utcnow()
    today = now.date()
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    # Sheet 1: Daily Report
    ws_daily = wb.active
    ws_daily.title = "Daily Report"
    ws_daily.append(["Date", "Employee", "Department", "Spoken Lang", "Confidence", "Employee Approved", "English Summary", "Completed", "Pending", "Tomorrow Plan", "Blockers", "Supervisor Feedback"])
    for s in all_summaries:
        d = _summary_to_dict(s, users_by_id)
        ws_daily.append([
            (d["meeting_date"] or "")[:19],
            d["employee_name"],
            d["department"],
            d["source_language"],
            f"{d['speaker_confidence'] or 0}%",
            "Yes" if d["approved_by_employee"] else "Pending",
            d["english_summary"],
            "; ".join(d["completed_work"]),
            "; ".join(d["pending_work"]),
            "; ".join(d["tomorrow_plan"]),
            "; ".join(d["blockers"]),
            d["manager_comment"],
        ])
    _style_headers(ws_daily, [19, 18, 15, 13, 12, 16, 40, 26, 26, 26, 22, 26])

    # Sheet 2: Task Tracker
    ws_tasks = wb.create_sheet("Task Tracker")
    ws_tasks.append(["Task Title", "Assignee", "Department", "Project", "Priority", "Workflow State", "Checked", "Status", "Deadline", "Overdue", "Carry-Forward", "Accepted", "Notes", "Expected Time", "Actual Time", "Completed At"])
    for t in all_tasks:
        td = _task_to_dict(t, users_by_id)
        ws_tasks.append([
            td["title"], td["assignee_name"], td["assignee_department"], td["project"],
            td["priority"], td["workflow_state"], "Yes" if td["checked"] else "No",
            td["status"], td["deadline"], "Yes" if td["is_overdue"] else "No",
            td["carry_forward_count"], "Yes" if td["accepted"] else "No", td["notes"],
            td["expected_label"], td["actual_label"] or "—", td["completed_label"] or "—",
        ])
    _style_headers(ws_tasks, [34, 18, 15, 16, 10, 14, 10, 13, 12, 10, 13, 10, 28, 14, 14, 20])

    # Sheet 3: Performance
    ws_perf = wb.create_sheet("Performance")
    ws_perf.append(["Employee", "Role", "Department", "Voice Enrolled", "Total Tasks", "Completed", "In Progress", "Pending", "Completion %", "Standup Streak"])
    for u in users:
        ut = [t for t in all_tasks if t.assignee_id == u.id]
        done = sum(1 for t in ut if t.status == "Completed")
        prog = sum(1 for t in ut if t.status == "In Progress")
        pend = sum(1 for t in ut if t.status == "Pending")
        pct = f"{round((done / len(ut)) * 100)}%" if ut else "0%"
        ws_perf.append([u.full_name, u.role.value, u.department or "General", "Yes" if u.voice_registered else "No", len(ut), done, prog, pend, pct, int(getattr(u, "streak_count", 0) or 0)])
    _style_headers(ws_perf, [22, 13, 16, 14, 12, 12, 12, 10, 13, 14])

    # Sheet 4: Attendance
    ws_att = wb.create_sheet("Attendance")
    ws_att.append(["Employee", "Department", "Type", "Timestamp (UTC)", "Method", "Decision", "Score", "Liveness", "Override Reason"])
    for a in all_att:
        u = users_by_id.get(a.user_id)
        ws_att.append([
            u.full_name if u else a.user_id,
            u.department if u else "",
            a.type.value,
            ensure_utc(a.timestamp).isoformat()[:19],
            a.method.value if a.method else "",
            a.decision.value if a.decision else "",
            round(a.score, 3) if a.score is not None else "",
            "Yes" if a.liveness_passed else "No",
            a.override_reason or "",
        ])
    _style_headers(ws_att, [20, 16, 11, 20, 11, 12, 10, 10, 28])

    # Sheet 5: Weekly Report
    ws_wk = wb.create_sheet("Weekly Report")
    ws_wk.append(["Employee", "Department", "Updates (7d)", "Completed (7d)", "Open Backlog", "Blockers Mentioned"])
    for u in users:
        us_wk = [s for s in all_summaries if s.user_id == u.id and s.meeting_date and ensure_utc(s.meeting_date) >= week_ago]
        ut_done_wk = [t for t in all_tasks if t.assignee_id == u.id and t.status == "Completed" and (t.updated_at or t.created_at) and ensure_utc(t.updated_at or t.created_at) >= week_ago]
        ut_open = [t for t in all_tasks if t.assignee_id == u.id and t.status != "Completed"]
        blk_cnt = sum(len(json.loads(s.blockers or "[]")) for s in us_wk)
        ws_wk.append([u.full_name, u.department or "General", len(us_wk), len(ut_done_wk), len(ut_open), blk_cnt])
    _style_headers(ws_wk, [22, 16, 14, 15, 14, 18])

    # Sheet 6: Monthly Report
    ws_mo = wb.create_sheet("Monthly Report")
    ws_mo.append(["Employee", "Department", "Updates (30d)", "Tasks Completed (30d)", "Overdue Tasks", "Carry-Forward Total", "Logged Hours"])
    for u in users:
        us_mo = [s for s in all_summaries if s.user_id == u.id and s.meeting_date and ensure_utc(s.meeting_date) >= month_ago]
        ut = [t for t in all_tasks if t.assignee_id == u.id]
        done_mo = [t for t in ut if t.status == "Completed" and (t.updated_at or t.created_at) and ensure_utc(t.updated_at or t.created_at) >= month_ago]
        overdue_cnt = sum(1 for t in ut if t.status != "Completed" and t.deadline and ensure_utc(t.deadline).date() < today)
        cf_sum = sum(int(getattr(t, "carry_forward_count", 0) or 0) for t in ut)
        hrs = round(sum(float(getattr(t, "logged_minutes", 0.0) or 0.0) for t in ut) / 60.0, 1)
        ws_mo.append([u.full_name, u.department or "General", len(us_mo), len(done_mo), overdue_cnt, cf_sum, hrs])
    _style_headers(ws_mo, [22, 16, 14, 20, 14, 18, 14])

    # Preserve summary tabs Team Overview & Voice Summaries (EN) alongside all 6 spec sheets
    ws_ov = wb.create_sheet("Team Overview")
    ws_ov.append(["Employee", "Role", "Department", "Voice Enrolled", "Total Tasks", "Completed", "Pending", "Completion %"])
    for u in users:
        ut = [t for t in all_tasks if t.assignee_id == u.id]
        done = sum(1 for t in ut if t.status == "Completed")
        pend = sum(1 for t in ut if t.status != "Completed")
        pct = f"{round((done / len(ut)) * 100)}%" if ut else "0%"
        ws_ov.append([u.full_name, u.role.value, u.department or "General", "Yes" if u.voice_registered else "No", len(ut), done, pend, pct])
    _style_headers(ws_ov, [22, 12, 16, 14, 12, 12, 10, 14])

    ws_sum = wb.create_sheet("Voice Summaries (EN)")
    ws_sum.append(["Date", "Employee", "Source Language", "Confidence", "English Summary", "Completed", "Pending", "Tomorrow Plan", "Blockers"])
    for s in all_summaries:
        d = _summary_to_dict(s, users_by_id)
        ws_sum.append([
            (d["meeting_date"] or "")[:19],
            d["employee_name"],
            d["source_language"],
            f"{d['speaker_confidence'] or 0}%",
            d["english_summary"],
            "; ".join(d["completed_work"]),
            "; ".join(d["pending_work"]),
            "; ".join(d["tomorrow_plan"]),
            "; ".join(d["blockers"]),
        ])
    _style_headers(ws_sum, [20, 20, 15, 12, 40, 26, 26, 26, 22])

    # Per-employee sheets preserved at end
    used_names = set(wb.sheetnames)
    for u in users:
        u_tasks = [t for t in all_tasks if t.assignee_id == u.id]
        base_name = "".join(c for c in u.full_name if c not in r'[]:*?/\\')[:28].strip() or u.username[:28]
        sheet_title = base_name
        suffix = 2
        while sheet_title in used_names:
            sheet_title = f"{base_name[:25]}_{suffix}"
            suffix += 1
        used_names.add(sheet_title)
        ws_emp = wb.create_sheet(sheet_title)
        ws_emp.append(["Task Title", "Project", "Priority", "Workflow State", "Status", "Deadline", "Accepted", "Notes"])
        for t in u_tasks:
            td = _task_to_dict(t, users_by_id)
            ws_emp.append([td["title"], td["project"], td["priority"], td["workflow_state"], td["status"], td["deadline"], "Yes" if td["accepted"] else "No", td["notes"]])
        _style_headers(ws_emp, [34, 18, 12, 15, 14, 14, 12, 34])

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="TaskMeet_Team_Report.xlsx"'},
    )


@router.get("/export-pdf")
async def export_team_pdf(
    period: str = Query("daily", pattern="^(daily|weekly|monthly)$"),
    client_ready: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Module 6: Export Daily, Weekly, Monthly, or Client-Ready vector-text PDF Report."""
    all_u = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    users = [u for u in visible_users_for_actor(actor, all_u) if u.role != RoleEnum.auditor]
    users_by_id = {u.id: u for u in users}
    allowed_ids = set(users_by_id.keys())

    days = 1 if period == "daily" else (7 if period == "weekly" else 30)
    cutoff = utcnow() - timedelta(days=days)
    all_tasks = [t for t in (await db.execute(select(Task).order_by(Task.created_at.desc()))).scalars().all() if t.assignee_id in allowed_ids]
    all_summaries = [
        s for s in (await db.execute(select(MeetingSummary).order_by(MeetingSummary.meeting_date.desc()))).scalars().all()
        if s.user_id in allowed_ids and s.meeting_date and ensure_utc(s.meeting_date) >= cutoff
    ]

    done_cnt = sum(1 for t in all_tasks if t.status == "Completed")
    pend_cnt = sum(1 for t in all_tasks if t.status != "Completed")

    if client_ready:
        sections = [
            ("Project Executive Summary", [
                f"Scope: {actor.department or 'All Teams'} | Period: {period.capitalize()}",
                f"Total Deliverables: {len(all_tasks)} | Completed: {done_cnt} | In Progress / Pending: {pend_cnt}",
            ]),
            ("Key Project Milestones", [
                f"[{t.project or 'General'}] {t.title} — Status: {t.status} (Target: {(ensure_utc(t.deadline).date().isoformat() if t.deadline else 'TBD')})"
                for t in all_tasks[:35]
            ] or ["No deliverables logged yet."]),
        ]
        title = f"TaskMeet Client Project Status ({period.capitalize()})"
    else:
        sections = [
            (f"{period.capitalize()} Executive Summary", [
                f"Generated for: {actor.full_name} ({actor.role.value}) | Department: {actor.department or 'All Teams'}",
                f"Team Size: {len(users)} | Stand-Up Reports ({period}): {len(all_summaries)} | Tasks Done: {done_cnt} | Open: {pend_cnt}",
            ]),
            ("Employee Stand-Up Reports", [
                f"{users_by_id[s.user_id].full_name if s.user_id in users_by_id else 'Member'} ({(s.meeting_date.date().isoformat() if s.meeting_date else '')}): {s.summary}"
                for s in all_summaries[:20]
            ] or ["No voice summaries recorded in this window."]),
            ("Task Tracker Highlights", [
                f"[{t.priority}] {t.title} -> {users_by_id[t.assignee_id].full_name if t.assignee_id in users_by_id else 'Unassigned'} | {t.status} ({getattr(t, 'workflow_state', 'Sent')})"
                for t in all_tasks[:25]
            ] or ["No tasks recorded."]),
        ]
        title = f"TaskMeet {period.capitalize()} Management Report"

    pdf_bytes = build_taskmeet_pdf(
        title=title,
        subtitle=f"Generated {utcnow().strftime('%Y-%m-%d %H:%M UTC')} | 100% Local TaskMeet Engine",
        sections=sections,
    )
    fname = f"TaskMeet_{'Client_' if client_ready else ''}{period}_Report.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
