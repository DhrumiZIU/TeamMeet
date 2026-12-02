"""app/services/workspace/activity.py — field-level change log (also the data source for flow reports)."""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models_workspace import WsActivity

_MAX_VALUE = 500


def _fmt(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(x) for x in value)
    text = str(value)
    return text if len(text) <= _MAX_VALUE else text[:_MAX_VALUE] + "…"


def record(db: AsyncSession, task_id: str, actor_id: str | None, field: str | None, old: Any = None,
           new: Any = None, kind: str = "field", meta: dict | None = None) -> WsActivity:
    """Append one activity row (caller commits)."""
    row = WsActivity(task_id=task_id, actor_id=actor_id, kind=kind, field=field, old_value=_fmt(old),
                     new_value=_fmt(new), meta=json.dumps(meta, default=str) if meta else None)
    db.add(row)
    return row


async def list_for_issue(db: AsyncSession, task_id: str, limit: int, offset: int) -> tuple[list[WsActivity], int]:
    total = (await db.execute(select(func.count(WsActivity.id)).where(WsActivity.task_id == task_id))).scalar_one()
    rows = (await db.execute(
        select(WsActivity).where(WsActivity.task_id == task_id)
        .order_by(WsActivity.created_at.desc(), WsActivity.id.desc()).limit(limit).offset(offset)
    )).scalars().all()
    return list(rows), int(total)


def to_dict(row: WsActivity, names: dict) -> dict:
    return {
        "id": row.id, "kind": row.kind, "field": row.field, "old": row.old_value, "new": row.new_value,
        "actor_id": row.actor_id, "actor_name": names.get(row.actor_id) or ("Automation" if row.actor_id is None else "Unknown"),
        "meta": json.loads(row.meta) if row.meta else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
