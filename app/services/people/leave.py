"""
app/services/people/leave.py — leave day counting, balances and users.on_leave sync.

An APPROVED leave that covers today sets the legacy `users.on_leave` flag and
`users.leave_until` (end of the last leave day, UTC) so What-If Leave, Fair Score
and the 7 PM stand-up reminder keep working unchanged. When no approved leave
covers today any more, the flag is cleared again — but only if it was set by this
module (leave_until is not NULL); a manual "On leave" toggle (PATCH /auth/me,
which never sets leave_until) is left alone.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.db.models import User, utcnow

LEAVE_TYPES = ("annual", "sick", "casual", "comp_off", "unpaid")
DEFAULT_ALLOWANCES = {"annual": 18.0, "sick": 10.0, "casual": 6.0, "comp_off": 0.0, "unpaid": None}


def people_cfg() -> dict:
    return get_config().get("people", {}) or {}


def allowance_for(leave_type: str) -> Optional[float]:
    al = dict(DEFAULT_ALLOWANCES)
    al.update(people_cfg().get("leave_allowances", {}) or {})
    v = al.get(leave_type)
    return None if v is None else float(v)


def working_weekdays() -> set[int]:
    return set(int(d) for d in people_cfg().get("working_weekdays", [0, 1, 2, 3, 4]))


def today_utc() -> date:
    return utcnow().date()


async def holidays_between(db: AsyncSession, start: date, end: date, department: Optional[str] = None,
                           include_optional: bool = False):
    from app.db.models_people import Holiday
    dept = (department or "").strip().lower()
    conds = [Holiday.date >= start, Holiday.date <= end]
    if dept:
        conds.append(or_(Holiday.department.is_(None), func.lower(func.trim(Holiday.department)) == dept))
    else:
        conds.append(Holiday.department.is_(None))
    if not include_optional:
        conds.append(Holiday.optional == False)  # noqa: E712
    return (await db.execute(select(Holiday).where(and_(*conds)).order_by(Holiday.date))).scalars().all()


async def count_leave_days(db: AsyncSession, user: User, start: date, end: date, half_day: bool = False) -> float:
    if end < start:
        return 0.0
    hol = {h.date for h in await holidays_between(db, start, end, user.department)}
    wk = working_weekdays()
    n = 0
    d = start
    while d <= end:
        if d.weekday() in wk and d not in hol:
            n += 1
        d += timedelta(days=1)
    if half_day and start == end:
        return 0.5 if n else 0.0
    return float(n)


async def balances(db: AsyncSession, user_id: str, year: int) -> list[dict]:
    from app.db.models_people import LeaveBalance, LeaveRequest
    rows = {b.leave_type: b for b in (await db.execute(select(LeaveBalance).where(
        LeaveBalance.user_id == user_id, LeaveBalance.year == year))).scalars().all()}
    reqs = (await db.execute(select(LeaveRequest).where(
        LeaveRequest.user_id == user_id, LeaveRequest.status.in_(("approved", "pending"))))).scalars().all()
    out = []
    for t in LEAVE_TYPES:
        used = sum(r.days for r in reqs if r.leave_type == t and r.status == "approved" and r.start_date.year == year)
        pending = sum(r.days for r in reqs if r.leave_type == t and r.status == "pending" and r.start_date.year == year)
        b = rows.get(t)
        allotted = float(b.allotted) if b is not None else allowance_for(t)
        carried = float(b.carried) if b is not None else 0.0
        available = None if allotted is None else round(allotted + carried - used, 2)
        out.append({"leave_type": t, "year": year, "allotted": allotted, "carried": carried, "used": round(used, 2),
                    "pending": round(pending, 2), "available": available, "unlimited": allotted is None})
    return out


async def available_for(db: AsyncSession, user_id: str, year: int, leave_type: str) -> Optional[float]:
    for b in await balances(db, user_id, year):
        if b["leave_type"] == leave_type:
            return b["available"]
    return None


def _end_of_day(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59), tzinfo=timezone.utc)


async def sync_user_leave(db: AsyncSession, user: User, today: Optional[date] = None) -> bool:
    """Align users.on_leave / leave_until with approved leave covering `today`. Returns True if changed."""
    from app.db.models_people import LeaveRequest
    today = today or today_utc()
    cover = (await db.execute(select(LeaveRequest).where(
        LeaveRequest.user_id == user.id, LeaveRequest.status == "approved",
        LeaveRequest.start_date <= today, LeaveRequest.end_date >= today,
    ).order_by(LeaveRequest.end_date.desc()))).scalars().first()
    if cover is not None:
        # Extend through back-to-back approved leave (e.g. Fri–Fri then Mon–Tue).
        end = cover.end_date
        while True:
            nxt = (await db.execute(select(LeaveRequest).where(
                LeaveRequest.user_id == user.id, LeaveRequest.status == "approved",
                LeaveRequest.start_date <= end + timedelta(days=1), LeaveRequest.end_date > end,
            ).order_by(LeaveRequest.end_date.desc()))).scalars().first()
            if nxt is None:
                break
            end = nxt.end_date
        until = _end_of_day(end)
        from app.core.security.auth import ensure_utc
        if not user.on_leave or ensure_utc(user.leave_until) != until:
            user.on_leave = True
            user.leave_until = until
            return True
        return False
    if user.leave_until is not None:
        user.on_leave = False
        user.leave_until = None
        return True
    return False


async def sync_users_leave(db: AsyncSession, users: Iterable[User]) -> int:
    n = 0
    for u in users:
        if await sync_user_leave(db, u):
            n += 1
    return n
