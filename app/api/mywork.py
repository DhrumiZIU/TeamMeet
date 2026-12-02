"""
app/api/mywork.py — Phase 5 "My Work" API (employee / sub-manager / manager self-service).

Everything here is scoped to the CALLER's own data; supervisors additionally see
leave requests / goals of people inside their scope (app/core/security/scope.py).
Auditors are strictly read-only (deny_read_only on every write).

  GET    /mywork/summary                         header cards (streak, mood, leave, timer, counts)
  GET    /mywork/focus                           today's top-3 (pins first, then auto-suggested)
  PUT    /mywork/focus                           pin / reorder (task_ids, max 3)      DELETE /mywork/focus
  GET    /mywork/calendar?month=YYYY-MM          task deadlines + my leave + holidays + minutes/day
  GET    /mywork/timer                           POST /mywork/timer/start   POST /mywork/timer/stop
  GET    /mywork/time-entries?start=&end=        POST /mywork/time-entries  DELETE /mywork/time-entries/{id}
  GET    /mywork/timesheet?week=YYYY-MM-DD       GET  /mywork/timesheet/export?week=  (xlsx, step-up)
  GET    /mywork/leave                           POST /mywork/leave         POST /mywork/leave/{id}/cancel
  GET    /mywork/leave/balances?year=            GET  /mywork/leave/preview?start=&end=&half_day=
  GET    /mywork/leave/approvals?status=         POST /mywork/leave/{id}/decision   (supervisor, in scope)
  GET    /mywork/holidays?year=
  GET    /mywork/goals?quarter=&user_id=         POST /mywork/goals  PATCH/DELETE /mywork/goals/{id}
  POST   /mywork/goals/{id}/key-results          PATCH/DELETE /mywork/key-results/{id}
  GET    /mywork/notifications                   GET/PUT /mywork/notification-prefs
"""
from __future__ import annotations

import io
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import ratelimit
from app.core.security.audit import write_audit
from app.core.security.auth import ensure_utc, require_roles, require_step_up, utcnow
from app.core.security.scope import (
    can_manage_user, can_view_user, deny_read_only, require_manage_user, require_view_user, scope_users,
)
from app.db.models import Notification, RoleEnum, Task, User
from app.db.models_people import (
    FocusPin, Goal, Holiday, KeyResult, LeaveRequest, NotificationPref, TimeEntry, DeferredNotification,
)
from app.db.session import get_db
from app.services.feature_flags import is_enabled_async
from app.services.people.leave import (
    LEAVE_TYPES, available_for, balances, count_leave_days, holidays_between, people_cfg, sync_user_leave, today_utc,
)
from app.services.people.notify import CATEGORIES, MANDATORY, flush_deferred, notify

router = APIRouter(prefix="/mywork", tags=["mywork"])

require_member = require_roles(RoleEnum.employee, RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin,
                               RoleEnum.auditor)
require_export = require_step_up(RoleEnum.employee, RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin)

HIDDEN_STATES = ("Draft", "Edited", "Checked")
PRIORITY_WEIGHT = {"highest": 5, "critical": 5, "high": 4, "medium": 3, "low": 2, "lowest": 1}
_QUARTER_RE = re.compile(r"^\d{4}-Q[1-4]$")


# ── helpers ──────────────────────────────────────────────────────────────────

def _iso(dt) -> Optional[str]:
    return ensure_utc(dt).isoformat() if dt else None


def _parse_date(v: Optional[str], field: str = "date") -> Optional[date]:
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid {field} (expected YYYY-MM-DD)")


def _day_start(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), tzinfo=timezone.utc)


def _current_quarter(d: Optional[date] = None) -> str:
    d = d or today_utc()
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def _max_timer_minutes() -> float:
    return float(people_cfg().get("max_timer_hours", 12)) * 60.0


def _task_brief(t: Task) -> dict:
    dl = ensure_utc(t.deadline)
    today = today_utc()
    return {
        "id": t.id, "title": t.title, "project": t.project or "General", "priority": t.priority or "Medium",
        "status": t.status or "Pending", "workflow_state": t.workflow_state or "Sent", "accepted": bool(t.accepted),
        "deadline": dl.date().isoformat() if dl else None,
        "is_overdue": bool(dl and dl.date() < today and t.status != "Completed"),
        "carry_forward_count": int(t.carry_forward_count or 0), "issue_key": getattr(t, "issue_key", None),
        "logged_minutes": round(float(t.logged_minutes or 0.0), 1), "estimated_hours": float(t.estimated_hours or 0.0),
        "proof_of_work": t.proof_of_work or "", "issue_note": t.issue_note or "",
    }


async def _my_open_tasks(db: AsyncSession, user: User) -> list[Task]:
    rows = (await db.execute(select(Task).where(Task.assignee_id == user.id, Task.status != "Completed"))).scalars().all()
    return [t for t in rows if (t.workflow_state or "Sent") not in HIDDEN_STATES]


async def _my_task(db: AsyncSession, user: User, task_id: Optional[str]) -> Optional[Task]:
    if not task_id:
        return None
    t = await db.get(Task, task_id)
    if t is None or t.assignee_id != user.id or (t.workflow_state or "Sent") in HIDDEN_STATES:
        raise HTTPException(status_code=404, detail="Task not found")
    return t


def _entry(e: TimeEntry, titles: dict | None = None) -> dict:
    now = utcnow()
    running = e.ended_at is None
    mins = (now - ensure_utc(e.started_at)).total_seconds() / 60.0 if running else float(e.minutes or 0.0)
    return {"id": e.id, "task_id": e.task_id, "task_title": (titles or {}).get(e.task_id),
            "started_at": _iso(e.started_at), "ended_at": _iso(e.ended_at), "running": running,
            "minutes": round(min(mins, _max_timer_minutes()), 2), "note": e.note or "", "source": e.source}


async def _running(db: AsyncSession, user_id: str) -> Optional[TimeEntry]:
    return (await db.execute(select(TimeEntry).where(TimeEntry.user_id == user_id, TimeEntry.ended_at.is_(None))
                             .limit(1))).scalars().first()


async def _titles(db: AsyncSession, ids) -> dict:
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    return {t.id: t.title for t in (await db.execute(select(Task).where(Task.id.in_(ids)))).scalars().all()}


async def _minutes_between(db: AsyncSession, user_id: str, start: datetime, end: datetime) -> float:
    v = (await db.execute(select(func.coalesce(func.sum(TimeEntry.minutes), 0.0)).where(
        TimeEntry.user_id == user_id, TimeEntry.ended_at.is_not(None),
        TimeEntry.started_at >= start, TimeEntry.started_at < end))).scalar()
    return float(v or 0.0)


def _is_supervisor(u: User) -> bool:
    return u.role in (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin)


# ── Summary ──────────────────────────────────────────────────────────────────

@router.get("/summary")
async def summary(db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    if await sync_user_leave(db, user):
        await db.commit()
    today = today_utc()
    monday = today - timedelta(days=today.weekday())
    running = await _running(db, user.id)
    titles = await _titles(db, [running.task_id] if running else [])
    unread = (await db.execute(select(func.count(Notification.id)).where(
        Notification.user_id == user.id, Notification.is_read == False))).scalar() or 0  # noqa: E712
    leave_today = (await db.execute(select(LeaveRequest).where(
        LeaveRequest.user_id == user.id, LeaveRequest.status == "approved",
        LeaveRequest.start_date <= today, LeaveRequest.end_date >= today))).scalars().first()
    upcoming = await holidays_between(db, today, today + timedelta(days=120), user.department, include_optional=True)
    pending_approvals = len(await _approval_rows(db, user, "pending")) if _is_supervisor(user) else 0
    return {
        "user": {"id": user.id, "full_name": user.full_name, "role": user.role.value, "department": user.department,
                 "streak_count": int(user.streak_count or 0) if user.streak_opt_in else 0,
                 "longest_streak": int(user.longest_streak or 0) if user.streak_opt_in else 0,
                 "streak_opt_in": bool(user.streak_opt_in), "mood_opt_in": bool(user.mood_opt_in),
                 "current_mood": user.current_mood, "on_leave": bool(user.on_leave),
                 "leave_until": _iso(user.leave_until)},
        "timer": _entry(running, titles) if running else None,
        "today_minutes": round(await _minutes_between(db, user.id, _day_start(today), _day_start(today + timedelta(days=1))), 1),
        "week_minutes": round(await _minutes_between(db, user.id, _day_start(monday), _day_start(monday + timedelta(days=7))), 1),
        "unread_notifications": int(unread),
        "leave_today": _leave(leave_today) if leave_today else None,
        "upcoming_holidays": [_holiday(h) for h in upcoming[:3]],
        "pending_approvals": pending_approvals,
        "can_approve_leave": _is_supervisor(user),
        "read_only": user.role == RoleEnum.auditor,
        "flags": {"mywork_timer": await is_enabled_async(db, "mywork_timer"),
                  "leave_self_service": await is_enabled_async(db, "leave_self_service")},
    }


# ── Focus mode: today's top 3 ────────────────────────────────────────────────

def _focus_score(t: Task, today: date) -> tuple[float, list[str]]:
    reasons = []
    w = PRIORITY_WEIGHT.get((t.priority or "Medium").lower(), 3)
    score = w * 10.0
    reasons.append(f"{t.priority or 'Medium'} priority")
    dl = ensure_utc(t.deadline)
    if dl:
        d = dl.date()
        if d < today:
            score += 35
            reasons.append("overdue")
        elif d == today:
            score += 25
            reasons.append("due today")
        elif d <= today + timedelta(days=2):
            score += 12
            reasons.append("due soon")
    cf = int(t.carry_forward_count or 0)
    if cf:
        score += min(cf, 5) * 6
        reasons.append(f"carried forward {cf}×")
    if t.status == "In Progress":
        score += 5
        reasons.append("already in progress")
    return score, reasons


@router.get("/focus")
async def get_focus(db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    today = today_utc()
    tasks = {t.id: t for t in await _my_open_tasks(db, user)}
    pins = (await db.execute(select(FocusPin).where(FocusPin.user_id == user.id, FocusPin.pin_date == today)
                             .order_by(FocusPin.position))).scalars().all()
    items, used = [], set()
    for p in pins:
        t = tasks.get(p.task_id)
        if t is None or len(items) >= 3:
            continue
        score, reasons = _focus_score(t, today)
        items.append({**_task_brief(t), "pinned": True, "score": score, "reasons": ["pinned by you"] + reasons})
        used.add(t.id)
    ranked = sorted(((_focus_score(t, today), t) for t in tasks.values() if t.id not in used),
                    key=lambda x: (-x[0][0], ensure_utc(x[1].deadline) or datetime.max.replace(tzinfo=timezone.utc)))
    suggestions = []
    for (score, reasons), t in ranked:
        row = {**_task_brief(t), "pinned": False, "score": score, "reasons": reasons}
        if len(items) < 3:
            items.append(row)
        else:
            suggestions.append(row)
    return {"date": today.isoformat(), "items": items, "others": suggestions[:12]}


class FocusBody(BaseModel):
    task_ids: list[str] = Field(default_factory=list, max_length=3)


@router.put("/focus")
async def set_focus(body: FocusBody, db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    deny_read_only(user)
    today = today_utc()
    seen = []
    for tid in body.task_ids:
        t = await _my_task(db, user, tid)
        if t.status == "Completed":
            raise HTTPException(status_code=409, detail="Completed tasks cannot be pinned")
        if tid not in seen:
            seen.append(tid)
    for p in (await db.execute(select(FocusPin).where(FocusPin.user_id == user.id, FocusPin.pin_date == today))).scalars().all():
        await db.delete(p)
    await db.flush()
    for i, tid in enumerate(seen):
        db.add(FocusPin(user_id=user.id, task_id=tid, pin_date=today, position=i))
    await db.commit()
    return await get_focus(db, user)


@router.delete("/focus")
async def clear_focus(db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    deny_read_only(user)
    for p in (await db.execute(select(FocusPin).where(FocusPin.user_id == user.id, FocusPin.pin_date == today_utc()))).scalars().all():
        await db.delete(p)
    await db.commit()
    return {"detail": "Focus pins cleared"}


# ── Calendar ─────────────────────────────────────────────────────────────────

@router.get("/calendar")
async def calendar(month: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}$"),
                   db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    today = today_utc()
    y, m = (int(month[:4]), int(month[5:7])) if month else (today.year, today.month)
    if not 1 <= m <= 12:
        raise HTTPException(status_code=422, detail="Invalid month")
    first = date(y, m, 1)
    nxt = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
    last = nxt - timedelta(days=1)
    rows = (await db.execute(select(Task).where(Task.assignee_id == user.id, Task.deadline.is_not(None)))).scalars().all()
    tasks = [_task_brief(t) for t in rows if (t.workflow_state or "Sent") not in HIDDEN_STATES
             and first <= ensure_utc(t.deadline).date() <= last]
    leaves = (await db.execute(select(LeaveRequest).where(
        LeaveRequest.user_id == user.id, LeaveRequest.status.in_(("approved", "pending")),
        LeaveRequest.start_date <= last, LeaveRequest.end_date >= first))).scalars().all()
    hol = await holidays_between(db, first, last, user.department, include_optional=True)
    entries = (await db.execute(select(TimeEntry).where(
        TimeEntry.user_id == user.id, TimeEntry.ended_at.is_not(None),
        TimeEntry.started_at >= _day_start(first), TimeEntry.started_at < _day_start(nxt)))).scalars().all()
    per_day: dict[str, float] = {}
    for e in entries:
        k = ensure_utc(e.started_at).date().isoformat()
        per_day[k] = round(per_day.get(k, 0.0) + float(e.minutes or 0.0), 1)
    return {"month": f"{y:04d}-{m:02d}", "first": first.isoformat(), "last": last.isoformat(), "tasks": tasks,
            "leave": [_leave(lr) for lr in leaves], "holidays": [_holiday(h) for h in hol], "minutes_per_day": per_day}


# ── Timer & time entries ─────────────────────────────────────────────────────

class TimerStart(BaseModel):
    task_id: Optional[str] = None
    note: Optional[str] = Field(None, max_length=500)
    switch: bool = False   # stop a running timer first instead of returning 409


async def _stop_entry(db: AsyncSession, e: TimeEntry) -> TimeEntry:
    now = utcnow()
    mins = max(0.0, (now - ensure_utc(e.started_at)).total_seconds() / 60.0)
    e.minutes = round(min(mins, _max_timer_minutes()), 2)
    e.ended_at = now
    if e.task_id and not e.synced_to_task:
        t = await db.get(Task, e.task_id)
        if t is not None:
            t.logged_minutes = round(float(t.logged_minutes or 0.0) + e.minutes, 2)
            e.synced_to_task = True
    return e


@router.get("/timer")
async def get_timer(db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    e = await _running(db, user.id)
    return {"running": _entry(e, await _titles(db, [e.task_id])) if e else None}


@router.post("/timer/start", status_code=201)
async def start_timer(body: TimerStart, db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    deny_read_only(user)
    task = await _my_task(db, user, body.task_id)
    stopped = None
    cur = await _running(db, user.id)
    if cur is not None:
        if not body.switch:
            raise HTTPException(status_code=409, detail="A timer is already running — stop it first.")
        stopped = _entry(await _stop_entry(db, cur))
        await db.flush()
    e = TimeEntry(user_id=user.id, task_id=task.id if task else None, started_at=utcnow(), note=(body.note or None),
                  source="timer")
    db.add(e)
    try:
        await db.commit()
    except IntegrityError:  # concurrent start hit the partial unique index
        await db.rollback()
        raise HTTPException(status_code=409, detail="A timer is already running — stop it first.")
    return {"running": _entry(e, await _titles(db, [e.task_id])), "stopped": stopped}


@router.post("/timer/stop")
async def stop_timer(db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    deny_read_only(user)
    e = await _running(db, user.id)
    if e is None:
        raise HTTPException(status_code=409, detail="No timer is running.")
    await _stop_entry(db, e)
    await db.commit()
    task_minutes = None
    if e.task_id:
        t = await db.get(Task, e.task_id)
        task_minutes = round(float(t.logged_minutes or 0.0), 2) if t else None
    return {"entry": _entry(e, await _titles(db, [e.task_id])), "task_logged_minutes": task_minutes}


class ManualEntry(BaseModel):
    task_id: Optional[str] = None
    date: str
    minutes: float = Field(gt=0, le=720)
    note: Optional[str] = Field(None, max_length=500)


@router.get("/time-entries")
async def list_entries(start: Optional[str] = None, end: Optional[str] = None,
                       limit: int = Query(200, ge=1, le=1000),
                       db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    s = _parse_date(start, "start") or (today_utc() - timedelta(days=30))
    e = _parse_date(end, "end") or today_utc()
    rows = (await db.execute(select(TimeEntry).where(
        TimeEntry.user_id == user.id, TimeEntry.started_at >= _day_start(s),
        TimeEntry.started_at < _day_start(e + timedelta(days=1))).order_by(TimeEntry.started_at.desc()).limit(limit))).scalars().all()
    titles = await _titles(db, [r.task_id for r in rows])
    return {"items": [_entry(r, titles) for r in rows]}


@router.post("/time-entries", status_code=201)
async def add_entry(body: ManualEntry, db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    deny_read_only(user)
    d = _parse_date(body.date)
    if d > today_utc() + timedelta(days=1):
        raise HTTPException(status_code=422, detail="Time cannot be logged in the future")
    task = await _my_task(db, user, body.task_id)
    start = datetime.combine(d, time(12, 0), tzinfo=timezone.utc)
    e = TimeEntry(user_id=user.id, task_id=task.id if task else None, started_at=start,
                  ended_at=start + timedelta(minutes=body.minutes), minutes=round(body.minutes, 2),
                  note=body.note or None, source="manual")
    if task is not None:
        task.logged_minutes = round(float(task.logged_minutes or 0.0) + e.minutes, 2)
        e.synced_to_task = True
    db.add(e)
    await db.commit()
    return {"entry": _entry(e, await _titles(db, [e.task_id]))}


@router.delete("/time-entries/{entry_id}")
async def delete_entry(entry_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    deny_read_only(user)
    e = await db.get(TimeEntry, entry_id)
    if e is None or e.user_id != user.id:
        raise HTTPException(status_code=404, detail="Time entry not found")
    if e.synced_to_task and e.task_id:
        t = await db.get(Task, e.task_id)
        if t is not None:
            t.logged_minutes = round(max(0.0, float(t.logged_minutes or 0.0) - float(e.minutes or 0.0)), 2)
    await db.delete(e)
    await db.commit()
    return {"detail": "Time entry deleted"}


async def _timesheet(db: AsyncSession, user: User, week: Optional[str]) -> dict:
    d = _parse_date(week, "week") or today_utc()
    monday = d - timedelta(days=d.weekday())
    days = [monday + timedelta(days=i) for i in range(7)]
    rows = (await db.execute(select(TimeEntry).where(
        TimeEntry.user_id == user.id, TimeEntry.ended_at.is_not(None),
        TimeEntry.started_at >= _day_start(monday), TimeEntry.started_at < _day_start(monday + timedelta(days=7)))
        .order_by(TimeEntry.started_at))).scalars().all()
    titles = await _titles(db, [r.task_id for r in rows])
    grid: dict[str, dict] = {}
    for r in rows:
        key = r.task_id or "__none__"
        g = grid.setdefault(key, {"task_id": r.task_id, "task_title": titles.get(r.task_id) or "No task (general)",
                                  "minutes": [0.0] * 7, "total": 0.0})
        idx = (ensure_utc(r.started_at).date() - monday).days
        if 0 <= idx < 7:
            g["minutes"][idx] = round(g["minutes"][idx] + float(r.minutes or 0.0), 2)
            g["total"] = round(g["total"] + float(r.minutes or 0.0), 2)
    day_totals = [round(sum(g["minutes"][i] for g in grid.values()), 2) for i in range(7)]
    return {"week_start": monday.isoformat(), "days": [x.isoformat() for x in days],
            "rows": sorted(grid.values(), key=lambda g: -g["total"]), "day_totals": day_totals,
            "total_minutes": round(sum(day_totals), 2), "entries": [_entry(r, titles) for r in rows]}


@router.get("/timesheet")
async def timesheet(week: Optional[str] = None, db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    return await _timesheet(db, user, week)


@router.get("/timesheet/export")
async def timesheet_export(request: Request, week: Optional[str] = None, db: AsyncSession = Depends(get_db),
                           user: User = Depends(require_export)):
    ratelimit.enforce(request, "export", subject=user.id)
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from app.services.export_palette import excel_header_style, excel_zebra_fill

    ts = await _timesheet(db, user, week)
    wb = Workbook()
    ws = wb.active
    ws.title = "Timesheet"
    head = ["Task"] + [date.fromisoformat(d).strftime("%a %d %b") for d in ts["days"]] + ["Total (h)"]
    ws.append(head)
    for r in ts["rows"]:
        ws.append([_xl_safe(r["task_title"])] + [round(m / 60.0, 2) for m in r["minutes"]] + [round(r["total"] / 60.0, 2)])
    ws.append(["Total"] + [round(m / 60.0, 2) for m in ts["day_totals"]] + [round(ts["total_minutes"] / 60.0, 2)])
    ws2 = wb.create_sheet("Entries")
    ws2.append(["Date", "Task", "Minutes", "Source", "Note"])
    for e in ts["entries"]:
        ws2.append([(e["started_at"] or "")[:10], _xl_safe(e["task_title"] or "No task"), e["minutes"], e["source"],
                    _xl_safe(e["note"])])
    fill, font = excel_header_style()
    zebra = excel_zebra_fill()
    for sheet, widths in ((ws, [42] + [12] * 7 + [11]), (ws2, [12, 42, 10, 10, 50])):
        for c in sheet[1]:
            c.fill, c.font = fill, font
        for i, w in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(i)].width = w
        for ridx in range(3, sheet.max_row + 1, 2):
            for c in sheet[ridx]:
                c.fill = zebra
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    await write_audit(db, "timesheet_exported", actor_id=user.id, target_id=user.id, request=request,
                      details={"week_start": ts["week_start"]})
    await db.commit()
    fname = f"timesheet_{re.sub(r'[^A-Za-z0-9_-]', '', user.username)}_{ts['week_start']}.xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})


def _xl_safe(v) -> str:
    s = str(v or "")
    return ("'" + s) if s[:1] in ("=", "+", "-", "@") else s


# ── Leave ────────────────────────────────────────────────────────────────────

def _leave(lr: LeaveRequest, users: dict | None = None) -> dict:
    u = (users or {}).get(lr.user_id)
    a = (users or {}).get(lr.approver_id) if lr.approver_id else None
    return {"id": lr.id, "user_id": lr.user_id, "user_name": u.full_name if u else None,
            "department": u.department if u else None, "leave_type": lr.leave_type,
            "start_date": lr.start_date.isoformat(), "end_date": lr.end_date.isoformat(), "half_day": bool(lr.half_day),
            "days": lr.days, "reason": lr.reason or "", "status": lr.status, "approver_id": lr.approver_id,
            "approver_name": a.full_name if a else None, "decided_at": _iso(lr.decided_at),
            "decision_note": lr.decision_note or "", "created_at": _iso(lr.created_at)}


def _holiday(h: Holiday) -> dict:
    return {"id": h.id, "date": h.date.isoformat(), "name": h.name, "department": h.department,
            "optional": bool(h.optional)}


class LeaveIn(BaseModel):
    leave_type: str = Field("annual")
    start_date: str
    end_date: str
    half_day: bool = False
    reason: Optional[str] = Field(None, max_length=1000)


@router.get("/leave")
async def my_leave(year: Optional[int] = Query(None, ge=2000, le=2100), db: AsyncSession = Depends(get_db),
                   user: User = Depends(require_member)):
    y = year or today_utc().year
    rows = (await db.execute(select(LeaveRequest).where(LeaveRequest.user_id == user.id)
                             .order_by(LeaveRequest.start_date.desc()).limit(200))).scalars().all()
    ids = {r.approver_id for r in rows if r.approver_id} | {user.id}
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()}
    hol = await holidays_between(db, date(y, 1, 1), date(y, 12, 31), user.department, include_optional=True)
    return {"items": [_leave(r, users) for r in rows], "balances": await balances(db, user.id, y),
            "holidays": [_holiday(h) for h in hol], "leave_types": list(LEAVE_TYPES), "year": y,
            "on_leave": bool(user.on_leave), "leave_until": _iso(user.leave_until)}


@router.get("/leave/balances")
async def my_balances(year: Optional[int] = Query(None, ge=2000, le=2100), db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_member)):
    y = year or today_utc().year
    return {"year": y, "items": await balances(db, user.id, y)}


@router.get("/leave/preview")
async def leave_preview(start: str, end: str, half_day: bool = False, db: AsyncSession = Depends(get_db),
                        user: User = Depends(require_member)):
    s, e = _parse_date(start, "start"), _parse_date(end, "end")
    if e < s:
        raise HTTPException(status_code=422, detail="End date is before start date")
    return {"days": await count_leave_days(db, user, s, e, half_day)}


async def _supervisors_for(db: AsyncSession, requester: User) -> list[User]:
    active = (await db.execute(select(User).where(User.is_active == True, User.id != requester.id))).scalars().all()  # noqa: E712
    sups = [u for u in active if u.role in (RoleEnum.sub_manager, RoleEnum.manager) and can_manage_user(u, requester)]
    if not sups:
        sups = [u for u in active if u.role == RoleEnum.admin]
    return sups


@router.post("/leave", status_code=201)
async def request_leave(body: LeaveIn, request: Request, db: AsyncSession = Depends(get_db),
                        user: User = Depends(require_member)):
    deny_read_only(user)
    if not await is_enabled_async(db, "leave_self_service"):
        raise HTTPException(status_code=403, detail="Leave self-service is disabled by the administrator.")
    if body.leave_type not in LEAVE_TYPES:
        raise HTTPException(status_code=422, detail=f"leave_type must be one of {', '.join(LEAVE_TYPES)}")
    s, e = _parse_date(body.start_date, "start_date"), _parse_date(body.end_date, "end_date")
    if e < s:
        raise HTTPException(status_code=422, detail="End date is before start date")
    if (e - s).days > 90:
        raise HTTPException(status_code=422, detail="A single request can cover at most 90 days")
    if body.half_day and s != e:
        raise HTTPException(status_code=422, detail="Half-day leave must be a single day")
    days = await count_leave_days(db, user, s, e, body.half_day)
    if days <= 0:
        raise HTTPException(status_code=422, detail="The selected dates contain no working days")
    overlap = (await db.execute(select(LeaveRequest.id).where(
        LeaveRequest.user_id == user.id, LeaveRequest.status.in_(("pending", "approved")),
        LeaveRequest.start_date <= e, LeaveRequest.end_date >= s).limit(1))).scalar_one_or_none()
    if overlap:
        raise HTTPException(status_code=409, detail="You already have leave requested for these dates")
    avail = await available_for(db, user.id, s.year, body.leave_type)
    if avail is not None:
        pending = sum(b["pending"] for b in await balances(db, user.id, s.year) if b["leave_type"] == body.leave_type)
        if days > avail - pending:
            raise HTTPException(status_code=409, detail=f"Insufficient {body.leave_type} balance "
                                                        f"({max(0.0, avail - pending):g} day(s) available)")
    lr = LeaveRequest(user_id=user.id, leave_type=body.leave_type, start_date=s, end_date=e, half_day=body.half_day,
                      days=days, reason=(body.reason or "").strip() or None, status="pending")
    db.add(lr)
    await db.flush()
    for sup in await _supervisors_for(db, user):
        await notify(db, sup.id, f"Leave request from {user.full_name}"[:200],
                     f"{body.leave_type.replace('_', ' ').title()} · {s.isoformat()} → {e.isoformat()} ({days:g} day(s))",
                     category="leave", link_section="leave")
    await write_audit(db, "leave_requested", actor_id=user.id, target_id=lr.id, request=request,
                      details={"leave_type": lr.leave_type, "days": days, "start": s.isoformat(), "end": e.isoformat()})
    await db.commit()
    return _leave(lr, {user.id: user})


@router.post("/leave/{leave_id}/cancel")
async def cancel_leave(leave_id: str, request: Request, db: AsyncSession = Depends(get_db),
                       user: User = Depends(require_member)):
    deny_read_only(user)
    lr = await db.get(LeaveRequest, leave_id)
    if lr is None or lr.user_id != user.id:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if lr.status == "pending" or (lr.status == "approved" and lr.end_date >= today_utc()):
        lr.status = "cancelled"
        lr.decided_at = utcnow()
    else:
        raise HTTPException(status_code=409, detail="This leave request can no longer be cancelled")
    await db.flush()
    await sync_user_leave(db, user)
    await write_audit(db, "leave_cancelled", actor_id=user.id, target_id=lr.id, request=request,
                      details={"leave_type": lr.leave_type, "days": lr.days})
    await db.commit()
    return _leave(lr, {user.id: user})


async def _approval_rows(db: AsyncSession, actor: User, status: str) -> list[tuple[LeaveRequest, User]]:
    visible = {u.id: u for u in (await db.execute(scope_users(select(User), actor))).scalars().all()}
    stmt = select(LeaveRequest).where(LeaveRequest.user_id.in_(list(visible) or [""]), LeaveRequest.user_id != actor.id)
    if status != "all":
        stmt = stmt.where(LeaveRequest.status == status)
    rows = (await db.execute(stmt.order_by(LeaveRequest.start_date.desc()).limit(300))).scalars().all()
    return [(r, visible[r.user_id]) for r in rows if can_manage_user(actor, visible[r.user_id])]


@router.get("/leave/approvals")
async def leave_approvals(status: str = Query("pending", pattern="^(pending|approved|rejected|cancelled|all)$"),
                          db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    if not _is_supervisor(actor):
        raise HTTPException(status_code=403, detail="Only supervisors can review leave requests")
    pairs = await _approval_rows(db, actor, status)
    users = {u.id: u for _, u in pairs}
    approver_ids = {r.approver_id for r, _ in pairs if r.approver_id}
    if approver_ids:
        users.update({u.id: u for u in (await db.execute(select(User).where(User.id.in_(approver_ids)))).scalars().all()})
    out = []
    for r, _ in pairs:
        row = _leave(r, users)
        if r.status == "pending":
            row["available"] = await available_for(db, r.user_id, r.start_date.year, r.leave_type)
        out.append(row)
    return {"items": out}


class LeaveDecision(BaseModel):
    approve: bool
    note: Optional[str] = Field(None, max_length=1000)


@router.post("/leave/{leave_id}/decision")
async def decide_leave(leave_id: str, body: LeaveDecision, request: Request, db: AsyncSession = Depends(get_db),
                       actor: User = Depends(require_member)):
    deny_read_only(actor)
    lr = await db.get(LeaveRequest, leave_id)
    requester = await db.get(User, lr.user_id) if lr else None
    if lr is None or requester is None or not can_view_user(actor, requester):
        raise HTTPException(status_code=404, detail="Leave request not found")   # IDOR-safe: out of scope → 404
    if not _is_supervisor(actor):
        raise HTTPException(status_code=403, detail="Only supervisors can approve leave")
    if requester.id == actor.id:
        raise HTTPException(status_code=403, detail="You cannot approve your own leave")
    require_manage_user(actor, requester)  # sub_manager: same department, employees only (403 otherwise)
    if lr.status != "pending":
        raise HTTPException(status_code=409, detail=f"This request is already {lr.status}")
    if body.approve:
        avail = await available_for(db, requester.id, lr.start_date.year, lr.leave_type)
        if avail is not None and lr.days > avail:
            raise HTTPException(status_code=409, detail=f"Insufficient {lr.leave_type} balance ({avail:g} day(s) left)")
    lr.status = "approved" if body.approve else "rejected"
    lr.approver_id = actor.id
    lr.decided_at = utcnow()
    lr.decision_note = (body.note or "").strip() or None
    await db.flush()
    await sync_user_leave(db, requester)
    await notify(db, requester.id, f"Leave {lr.status}",
                 f"Your {lr.leave_type.replace('_', ' ')} leave {lr.start_date.isoformat()} → {lr.end_date.isoformat()} "
                 f"was {lr.status} by {actor.full_name}." + (f" Note: {lr.decision_note}" if lr.decision_note else ""),
                 category="leave", link_section="leave")
    await write_audit(db, f"leave_{lr.status}", actor_id=actor.id, target_id=lr.id, request=request,
                      details={"requester_id": requester.id, "leave_type": lr.leave_type, "days": lr.days,
                               "start": lr.start_date.isoformat(), "end": lr.end_date.isoformat()})
    await db.commit()
    return _leave(lr, {requester.id: requester, actor.id: actor})


@router.get("/holidays")
async def list_holidays(year: Optional[int] = Query(None, ge=2000, le=2100), db: AsyncSession = Depends(get_db),
                        user: User = Depends(require_member)):
    y = year or today_utc().year
    if user.role in (RoleEnum.admin, RoleEnum.auditor, RoleEnum.manager):
        rows = (await db.execute(select(Holiday).where(Holiday.date >= date(y, 1, 1), Holiday.date <= date(y, 12, 31))
                                 .order_by(Holiday.date))).scalars().all()
    else:
        rows = await holidays_between(db, date(y, 1, 1), date(y, 12, 31), user.department, include_optional=True)
    return {"year": y, "items": [_holiday(h) for h in rows]}


# ── Goals / OKRs ─────────────────────────────────────────────────────────────

def _kr_progress(k: KeyResult) -> float:
    span = float(k.target_value) - float(k.start_value)
    if span == 0:
        return 1.0 if float(k.current_value) >= float(k.target_value) else 0.0
    return max(0.0, min(1.0, (float(k.current_value) - float(k.start_value)) / span))


def _kr(k: KeyResult) -> dict:
    return {"id": k.id, "goal_id": k.goal_id, "title": k.title, "start_value": k.start_value,
            "target_value": k.target_value, "current_value": k.current_value, "unit": k.unit or "",
            "progress": round(_kr_progress(k), 4), "position": k.position}


def _goal(g: Goal, krs: list[KeyResult], owner: Optional[User]) -> dict:
    prog = (sum(_kr_progress(k) for k in krs) / len(krs)) if krs else (1.0 if g.status == "done" else 0.0)
    return {"id": g.id, "owner_id": g.owner_id, "owner_name": owner.full_name if owner else None, "title": g.title,
            "description": g.description or "", "quarter": g.quarter, "status": g.status,
            "progress": round(prog, 4), "key_results": [_kr(k) for k in sorted(krs, key=lambda x: x.position)],
            "created_at": _iso(g.created_at), "updated_at": _iso(g.updated_at)}


GOAL_STATUSES = "^(on_track|at_risk|off_track|done)$"


class KRIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    start_value: float = 0.0
    target_value: float = 100.0
    current_value: float = 0.0
    unit: Optional[str] = Field(None, max_length=24)


class KRPatch(BaseModel):
    title: Optional[str] = Field(None, min_length=2, max_length=200)
    start_value: Optional[float] = None
    target_value: Optional[float] = None
    current_value: Optional[float] = None
    unit: Optional[str] = Field(None, max_length=24)


class GoalIn(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: Optional[str] = Field(None, max_length=4000)
    quarter: Optional[str] = None
    status: str = Field("on_track", pattern=GOAL_STATUSES)
    owner_id: Optional[str] = None
    key_results: list[KRIn] = Field(default_factory=list, max_length=10)


class GoalPatch(BaseModel):
    title: Optional[str] = Field(None, min_length=3, max_length=200)
    description: Optional[str] = Field(None, max_length=4000)
    quarter: Optional[str] = None
    status: Optional[str] = Field(None, pattern=GOAL_STATUSES)


def _check_quarter(q: Optional[str]) -> str:
    q = q or _current_quarter()
    if not _QUARTER_RE.match(q):
        raise HTTPException(status_code=422, detail="quarter must look like 2026-Q4")
    return q


async def _goal_access(db: AsyncSession, actor: User, goal_id: str, write: bool) -> tuple[Goal, User]:
    if write:
        deny_read_only(actor)  # auditor: 403 before any lookup
    g = await db.get(Goal, goal_id)
    owner = await db.get(User, g.owner_id) if g else None
    if g is None or owner is None:
        raise HTTPException(status_code=404, detail="Goal not found")
    if owner.id == actor.id:
        if write:
            deny_read_only(actor)
        return g, owner
    require_view_user(actor, owner)          # 404 outside scope
    if write:
        deny_read_only(actor)
        require_manage_user(actor, owner)    # 403 when visible but not manageable
    return g, owner


async def _krs_for(db: AsyncSession, goal_ids: list[str]) -> dict[str, list[KeyResult]]:
    out: dict[str, list[KeyResult]] = {gid: [] for gid in goal_ids}
    if goal_ids:
        for k in (await db.execute(select(KeyResult).where(KeyResult.goal_id.in_(goal_ids)))).scalars().all():
            out.setdefault(k.goal_id, []).append(k)
    return out


@router.get("/goals")
async def list_goals(quarter: Optional[str] = None, user_id: Optional[str] = None,
                     db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    owner = actor
    if user_id and user_id != actor.id:
        owner = require_view_user(actor, await db.get(User, user_id))
    stmt = select(Goal).where(Goal.owner_id == owner.id)
    if quarter:
        stmt = stmt.where(Goal.quarter == _check_quarter(quarter))
    goals = (await db.execute(stmt.order_by(Goal.quarter.desc(), Goal.created_at))).scalars().all()
    krs = await _krs_for(db, [g.id for g in goals])
    quarters = sorted({g.quarter for g in (await db.execute(select(Goal).where(Goal.owner_id == owner.id))).scalars().all()}
                      | {_current_quarter()}, reverse=True)
    return {"owner_id": owner.id, "quarter": quarter, "current_quarter": _current_quarter(), "quarters": quarters,
            "items": [_goal(g, krs.get(g.id, []), owner) for g in goals]}


@router.post("/goals", status_code=201)
async def create_goal(body: GoalIn, request: Request, db: AsyncSession = Depends(get_db),
                      actor: User = Depends(require_member)):
    deny_read_only(actor)
    owner = actor
    if body.owner_id and body.owner_id != actor.id:
        owner = require_manage_user(actor, await db.get(User, body.owner_id))
    g = Goal(owner_id=owner.id, title=body.title.strip(), description=(body.description or "").strip() or None,
             quarter=_check_quarter(body.quarter), status=body.status, created_by=actor.id)
    db.add(g)
    await db.flush()
    krs = []
    for i, k in enumerate(body.key_results):
        kr = KeyResult(goal_id=g.id, title=k.title.strip(), start_value=k.start_value, target_value=k.target_value,
                       current_value=k.current_value, unit=k.unit, position=i)
        db.add(kr)
        krs.append(kr)
    if owner.id != actor.id:
        await notify(db, owner.id, "New goal assigned", f"{actor.full_name} added the goal “{g.title}” ({g.quarter}).",
                     category="goals", link_section="goals")
    await db.commit()
    return _goal(g, krs, owner)


@router.patch("/goals/{goal_id}")
async def update_goal(goal_id: str, body: GoalPatch, db: AsyncSession = Depends(get_db),
                      actor: User = Depends(require_member)):
    g, owner = await _goal_access(db, actor, goal_id, write=True)
    if body.title is not None:
        g.title = body.title.strip()
    if body.description is not None:
        g.description = body.description.strip() or None
    if body.quarter is not None:
        g.quarter = _check_quarter(body.quarter)
    if body.status is not None:
        g.status = body.status
    g.updated_at = utcnow()
    await db.commit()
    return _goal(g, (await _krs_for(db, [g.id]))[g.id], owner)


@router.delete("/goals/{goal_id}")
async def delete_goal(goal_id: str, db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    g, _ = await _goal_access(db, actor, goal_id, write=True)
    for k in (await db.execute(select(KeyResult).where(KeyResult.goal_id == g.id))).scalars().all():
        await db.delete(k)
    await db.delete(g)
    await db.commit()
    return {"detail": "Goal deleted"}


@router.post("/goals/{goal_id}/key-results", status_code=201)
async def add_kr(goal_id: str, body: KRIn, db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    g, owner = await _goal_access(db, actor, goal_id, write=True)
    existing = (await _krs_for(db, [g.id]))[g.id]
    if len(existing) >= 10:
        raise HTTPException(status_code=409, detail="A goal can have at most 10 key results")
    kr = KeyResult(goal_id=g.id, title=body.title.strip(), start_value=body.start_value, target_value=body.target_value,
                   current_value=body.current_value, unit=body.unit, position=len(existing))
    db.add(kr)
    g.updated_at = utcnow()
    await db.commit()
    return _goal(g, existing + [kr], owner)


async def _kr_access(db: AsyncSession, actor: User, kr_id: str) -> tuple[KeyResult, Goal, User]:
    deny_read_only(actor)
    kr = await db.get(KeyResult, kr_id)
    if kr is None:
        raise HTTPException(status_code=404, detail="Key result not found")
    g, owner = await _goal_access(db, actor, kr.goal_id, write=True)
    return kr, g, owner


@router.patch("/key-results/{kr_id}")
async def update_kr(kr_id: str, body: KRPatch, db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    kr, g, owner = await _kr_access(db, actor, kr_id)
    for f in ("title", "start_value", "target_value", "current_value", "unit"):
        v = getattr(body, f)
        if v is not None:
            setattr(kr, f, v.strip() if isinstance(v, str) else v)
    g.updated_at = utcnow()
    await db.commit()
    return _goal(g, (await _krs_for(db, [g.id]))[g.id], owner)


@router.delete("/key-results/{kr_id}")
async def delete_kr(kr_id: str, db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    kr, g, owner = await _kr_access(db, actor, kr_id)
    await db.delete(kr)
    await db.commit()
    return _goal(g, (await _krs_for(db, [g.id]))[g.id], owner)


# ── Notification center ──────────────────────────────────────────────────────

def _prefs_view(p: Optional[NotificationPref]) -> dict:
    cats = {}
    if p is not None and p.categories:
        try:
            cats = json.loads(p.categories)
        except ValueError:
            cats = {}
    return {"categories": [{"key": k, "label": lbl, "description": desc, "mandatory": k in MANDATORY,
                            "enabled": True if k in MANDATORY else bool(cats.get(k, True))}
                           for k, (lbl, desc) in CATEGORIES.items()],
            "quiet_enabled": bool(p.quiet_enabled) if p else False,
            "quiet_start": p.quiet_start if p else "22:00", "quiet_end": p.quiet_end if p else "07:00",
            "tz_offset_minutes": p.tz_offset_minutes if p else None}


@router.get("/notifications")
async def notifications(category: Optional[str] = Query(None, max_length=48), unread_only: bool = False,
                        db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    if await flush_deferred(db, user.id):
        await db.commit()
    stmt = select(Notification).where(Notification.user_id == user.id)
    if category:
        stmt = stmt.where(Notification.category == category)
    if unread_only:
        stmt = stmt.where(Notification.is_read == False)  # noqa: E712
    rows = (await db.execute(stmt.order_by(Notification.created_at.desc()).limit(100))).scalars().all()
    unread = (await db.execute(select(func.count(Notification.id)).where(
        Notification.user_id == user.id, Notification.is_read == False))).scalar() or 0  # noqa: E712
    held = (await db.execute(select(func.count(DeferredNotification.id)).where(
        DeferredNotification.user_id == user.id))).scalar() or 0
    return {"unread_count": int(unread), "deferred_count": int(held),
            "categories": {k: v[0] for k, v in CATEGORIES.items()},
            "items": [{"id": n.id, "title": n.title, "message": n.message, "category": n.category,
                       "link_section": n.link_section, "is_read": n.is_read, "created_at": _iso(n.created_at)}
                      for n in rows]}


@router.get("/notification-prefs")
async def get_prefs(db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    return _prefs_view(await db.get(NotificationPref, user.id))


class PrefsIn(BaseModel):
    categories: dict[str, bool] = Field(default_factory=dict)
    quiet_enabled: Optional[bool] = None
    quiet_start: Optional[str] = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_end: Optional[str] = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    tz_offset_minutes: Optional[int] = Field(None, ge=-840, le=840)


@router.put("/notification-prefs")
async def put_prefs(body: PrefsIn, db: AsyncSession = Depends(get_db), user: User = Depends(require_member)):
    deny_read_only(user)
    unknown = [k for k in body.categories if k not in CATEGORIES]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown categories: {', '.join(unknown[:5])}")
    p = await db.get(NotificationPref, user.id)
    if p is None:
        p = NotificationPref(user_id=user.id)
        db.add(p)
    cats = {}
    if p.categories:
        try:
            cats = json.loads(p.categories)
        except ValueError:
            cats = {}
    for k, v in body.categories.items():
        cats[k] = True if k in MANDATORY else bool(v)
    p.categories = json.dumps(cats, sort_keys=True)
    if body.quiet_enabled is not None:
        p.quiet_enabled = body.quiet_enabled
    if body.quiet_start is not None:
        p.quiet_start = body.quiet_start
    if body.quiet_end is not None:
        p.quiet_end = body.quiet_end
    if body.tz_offset_minutes is not None:
        p.tz_offset_minutes = body.tz_offset_minutes
    p.updated_at = utcnow()
    await db.commit()
    return _prefs_view(p)
