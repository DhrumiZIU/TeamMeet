"""
app/api/notifications.py
In-app Notification inbox, 7:00 PM stand-up trigger, and leave status controls.
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.auth import get_current_user, require_supervisor
from app.db.models import Notification, User
from app.db.session import get_db
from app.services.notifications import process_scheduled_jobs, trigger_daily_standup_reminders

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("")
async def list_my_notifications(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rows = list(
        (await db.execute(
            select(Notification)
            .where(Notification.user_id == current_user.id)
            .order_by(Notification.created_at.desc())
            .limit(40)
        )).scalars().all()
    )
    return {
        "unread_count": sum(1 for r in rows if not r.is_read),
        "items": [
            {
                "id": r.id,
                "title": r.title,
                "message": r.message,
                "category": r.category,
                "link_section": r.link_section,
                "is_read": r.is_read,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


@router.post("/{notif_id}/read")
async def mark_read(
    notif_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    n = (await db.execute(select(Notification).where(Notification.id == notif_id))).scalar_one_or_none()
    if not n or n.user_id != current_user.id:
        raise HTTPException(404, "Notification not found")
    n.is_read = True
    await db.commit()
    return {"id": notif_id, "is_read": True}


@router.post("/read-all")
async def mark_all_read(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rows = list(
        (await db.execute(
            select(Notification).where(Notification.user_id == current_user.id, Notification.is_read == False)
        )).scalars().all()
    )
    for r in rows:
        r.is_read = True
    await db.commit()
    return {"marked_read": len(rows)}


@router.delete("/{notif_id}")
async def delete_notification(
    notif_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    n = (await db.execute(select(Notification).where(Notification.id == notif_id))).scalar_one_or_none()
    if not n or n.user_id != current_user.id:
        raise HTTPException(404, "Notification not found")
    await db.delete(n)
    await db.commit()
    return {"deleted": notif_id}


@router.post("/trigger-standup")
async def trigger_standup_now(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_supervisor),
):
    """Trigger the 7:00 PM Daily Voice Stand-Up notification to all active team members (skips users on leave)."""
    sent = await trigger_daily_standup_reminders(db)
    jobs = await process_scheduled_jobs(db)
    await db.commit()
    return {"standup_reminders_sent": sent, **jobs}
