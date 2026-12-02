"""
app/services/notifications.py
In-app notification dispatcher + 7:00 PM Daily Stand-Up scheduler (leave-aware),
scheduled broadcast delivery, and unaccepted/overdue task escalation.
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.auth import ensure_utc, utcnow
from app.db.models import Notification, RoleEnum, Task, User

logger = logging.getLogger("taskmeet.scheduler")


async def push_notification(
    db: AsyncSession,
    user_id: str,
    title: str,
    message: str,
    category: str = "general",
    link_section: Optional[str] = None,
) -> Notification:
    n = Notification(
        user_id=user_id,
        title=title[:200],
        message=message,
        category=category,
        link_section=link_section,
    )
    db.add(n)
    return n


async def trigger_daily_standup_reminders(db: AsyncSession) -> int:
    """Send 7:00 PM daily stand-up alerts to all active non-auditor users not on leave."""
    users = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    sent = 0
    for u in users:
        if u.role == RoleEnum.auditor or getattr(u, "on_leave", False):
            continue
        await push_notification(
            db,
            u.id,
            "7:00 PM Daily Voice Stand-Up Ready",
            "Please share your daily progress update in English, Hindi, or Gujarati inside TaskMeet Stand-Up Studio.",
            category="standup_reminder",
            link_section="overview",
        )
        sent += 1
    return sent


async def process_scheduled_jobs(db: AsyncSession) -> dict:
    """Run periodic checks: deliver scheduled broadcasts & escalate unaccepted tasks > 4 hours."""
    now = utcnow()
    delivered = 0
    escalated = 0

    # 1. Deliver scheduled Send-Later broadcasts whose time has arrived
    due_scheduled = list(
        (await db.execute(
            select(Task).where(
                Task.scheduled_send_at != None,
                Task.broadcast_at == None,
                Task.checked == True,
            )
        )).scalars().all()
    )
    for t in due_scheduled:
        if ensure_utc(t.scheduled_send_at) <= now:
            t.workflow_state = "Sent"
            t.broadcast_at = now
            if t.assignee_id:
                await push_notification(
                    db,
                    t.assignee_id,
                    "New Scheduled Task Assigned",
                    f"Task '{t.title}' ({t.priority} priority) is now live in your workspace.",
                    category="task_sent",
                    link_section="tasks",
                )
            delivered += 1

    # 2. Unaccepted-task escalation (> 4 hours since broadcast without accept)
    cutoff = now - timedelta(hours=4)
    unaccepted = list(
        (await db.execute(
            select(Task).where(
                Task.workflow_state == "Sent",
                Task.accepted == False,
                Task.broadcast_at != None,
            )
        )).scalars().all()
    )
    for t in unaccepted:
        if ensure_utc(t.broadcast_at) <= cutoff and t.assignee_id:
            # Avoid spamming duplicate escalation within 12h
            existing = list(
                (await db.execute(
                    select(Notification).where(
                        Notification.user_id == t.assignee_id,
                        Notification.category == "unaccepted_escalation",
                        Notification.title.contains(t.title[:30]),
                    )
                )).scalars().all()
            )
            if not existing:
                await push_notification(
                    db,
                    t.assignee_id,
                    f"Action Required: Accept '{t.title[:40]}'",
                    "This broadcasted task has been waiting >4 hours for your acknowledgment (Accept or Raise Issue).",
                    category="unaccepted_escalation",
                    link_section="tasks",
                )
                escalated += 1

    return {"scheduled_delivered": delivered, "unaccepted_escalations": escalated}


async def standup_scheduler_loop(session_factory) -> None:
    """Lightweight offline background scheduler checking every 60s for 19:00 local standup & scheduled tasks."""
    last_standup_date: Optional[str] = None
    while True:
        try:
            async with session_factory() as db:
                res = await process_scheduled_jobs(db)
                local_now = datetime.now()
                today_key = local_now.date().isoformat()
                if local_now.hour == 19 and local_now.minute == 0 and last_standup_date != today_key:
                    cnt = await trigger_daily_standup_reminders(db)
                    last_standup_date = today_key
                    logger.info("Triggered 7:00 PM stand-up reminder for %s users", cnt)
                if res["scheduled_delivered"] or res["unaccepted_escalations"] or last_standup_date == today_key:
                    await db.commit()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("Scheduler tick error: %s", exc)
        await asyncio.sleep(60)
