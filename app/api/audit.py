"""
app/api/audit.py
GET /audit-log, GET /audit-log/verify  (auditor + admin)
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.db.models import AuditLog, RoleEnum, User
from app.core.security.auth import require_roles
from app.core.security.audit import verify_audit_chain

router = APIRouter(tags=["audit"])
require_audit_viewer = require_roles(RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor)


@router.get("/audit-log")
async def get_audit_log(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_audit_viewer),
):
    result = await db.execute(
        select(AuditLog).order_by(AuditLog.id.desc()).offset(skip).limit(limit)
    )
    rows = result.scalars().all()
    return [
        {"id": r.id, "action": r.action, "actor_id": r.actor_id,
         "target_id": r.target_id, "details": r.details,
         "timestamp": r.timestamp.isoformat(), "ip_address": r.ip_address}
        for r in rows
    ]


@router.get("/audit-log/verify")
async def verify_log(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_audit_viewer),
):
    """Re-computes every hash in the audit chain. Reports first broken entry."""
    return await verify_audit_chain(db)
