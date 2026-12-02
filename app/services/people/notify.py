"""
app/services/people/notify.py — preference-aware wrapper around push_notification.

    from app.services.people.notify import notify
    await notify(db, user_id, "Leave approved", "…", category="leave", link_section="leave")

* category switched OFF by the user → nothing is created (returns None)
* inside the user's quiet hours     → held in `deferred_notifications` and delivered
                                      by `flush_deferred()` once quiet hours end
* MANDATORY categories (security)   → always delivered immediately
`push_notification`'s signature and behaviour are unchanged.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Notification, utcnow
from app.services.notifications import push_notification

# Category catalogue shown in the preferences UI (label, description).
CATEGORIES: dict[str, tuple[str, str]] = {
    "task_sent": ("New tasks", "A supervisor sent you a task."),
    "task_edited": ("Task changes", "A task assigned to you was edited."),
    "unaccepted_escalation": ("Acceptance reminders", "Tasks waiting for your Accept / Raise issue."),
    "carry_forward": ("Carry-forward", "Unfinished tasks moved to the next day."),
    "blocker_escalation": ("Blockers & issues", "Issues raised on tasks you supervise."),
    "report_feedback": ("Report feedback", "Feedback on your stand-up summaries."),
    "standup_reminder": ("Stand-up reminders", "The 7 PM daily voice stand-up reminder."),
    "workspace": ("Workspace activity", "Comments, mentions and watchers in the sprint workspace."),
    "leave": ("Leave", "Leave requests and decisions."),
    "goals": ("Goals", "Goal / OKR updates."),
    "timesheet": ("Timesheets", "Timer and timesheet reminders."),
    "general": ("General", "Everything else."),
    "security": ("Security (always on)", "Sign-ins, MFA and account security — cannot be turned off."),
}
MANDATORY = {"security"}
_HHMM = "%H:%M"


def _parse_hhmm(v: str, fallback: str) -> time:
    try:
        return datetime.strptime(v or fallback, _HHMM).time()
    except ValueError:
        return datetime.strptime(fallback, _HHMM).time()


def _local_now(pref, now: Optional[datetime] = None) -> datetime:
    now = now or utcnow()
    if pref is not None and pref.tz_offset_minutes is not None:
        return (now.astimezone(timezone.utc) + timedelta(minutes=int(pref.tz_offset_minutes))).replace(tzinfo=None)
    return now.astimezone().replace(tzinfo=None)  # server local time (local-first default)


def in_quiet_hours(pref, now: Optional[datetime] = None) -> bool:
    if pref is None or not pref.quiet_enabled:
        return False
    start, end = _parse_hhmm(pref.quiet_start, "22:00"), _parse_hhmm(pref.quiet_end, "07:00")
    t = _local_now(pref, now).time()
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end  # window crosses midnight


def quiet_ends_at(pref, now: Optional[datetime] = None) -> datetime:
    """UTC instant at which the current quiet window ends."""
    now = now or utcnow()
    local = _local_now(pref, now)
    end = _parse_hhmm(pref.quiet_end, "07:00")
    candidate = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    delta = candidate - local
    return now + delta


def category_enabled(pref, category: str) -> bool:
    if category in MANDATORY or pref is None or not pref.categories:
        return True
    try:
        cats = json.loads(pref.categories)
    except (TypeError, ValueError):
        return True
    return bool(cats.get(category, True))


async def get_pref(db: AsyncSession, user_id: str):
    from app.db.models_people import NotificationPref
    return await db.get(NotificationPref, user_id)


async def notify(
    db: AsyncSession,
    user_id: str,
    title: str,
    message: str,
    category: str = "general",
    link_section: Optional[str] = None,
    *,
    urgent: bool = False,
) -> Optional[Notification]:
    """Preference-aware push. Returns the Notification, or None when suppressed/deferred."""
    from app.db.models_people import DeferredNotification
    pref = await get_pref(db, user_id)
    if not urgent and not category_enabled(pref, category):
        return None
    if not urgent and category not in MANDATORY and in_quiet_hours(pref):
        db.add(DeferredNotification(user_id=user_id, title=title[:200], message=message, category=category,
                                    link_section=link_section, deliver_after=quiet_ends_at(pref)))
        return None
    return await push_notification(db, user_id, title, message, category=category, link_section=link_section)


async def flush_deferred(db: AsyncSession, user_id: str) -> int:
    """Deliver held-back notifications whose quiet window has ended (caller commits)."""
    from app.core.security.auth import ensure_utc
    from app.db.models_people import DeferredNotification
    now = utcnow()
    rows = (await db.execute(select(DeferredNotification).where(DeferredNotification.user_id == user_id))).scalars().all()
    pref = await get_pref(db, user_id) if rows else None
    quiet = in_quiet_hours(pref, now)
    n = 0
    for r in rows:
        if ensure_utc(r.deliver_after) <= now or not quiet:
            if category_enabled(pref, r.category):
                await push_notification(db, user_id, r.title, r.message, category=r.category, link_section=r.link_section)
                n += 1
            await db.delete(r)
    return n
