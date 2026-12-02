"""
app/api/privacy.py
POST /privacy/withdraw-consent, GET /privacy/export
Implements India DPDP Act 2023 rights.
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import json

from app.db.session import get_db
from app.db.models import User, Consent, Embedding, Attendance, RoleEnum
from app.core.security.auth import get_current_user, require_admin, require_manager, utcnow
from app.core.security.audit import write_audit
from app.services.retention import run_retention_cleanup

router = APIRouter(prefix="/privacy", tags=["privacy"])


@router.post("/withdraw-consent")
async def withdraw_consent(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Withdraw voice processing consent → immediately deletes voice embeddings.

    Company policy: users cannot remove their own enrolled voice. Only an administrator may do this
    (Security Center → data-subject requests, which uses DELETE /users/{id}/voice for other users)."""
    if user.role != RoleEnum.admin:
        raise HTTPException(
            403,
            "Voice profiles cannot be removed by users. Please contact your administrator if your voice data must be erased.",
        )
    # Mark consent withdrawn
    result = await db.execute(
        select(Consent).where(Consent.user_id == user.id, Consent.withdrawn_at == None)
    )
    for c in result.scalars().all():
        c.withdrawn_at = utcnow()

    # Delete all voice embeddings
    result2 = await db.execute(select(Embedding).where(Embedding.user_id == user.id))
    for emb in result2.scalars().all():
        await db.delete(emb)

    user.voice_registered = False
    user.enrollment_step  = 0

    ip = request.client.host if request.client else None
    await write_audit(db, "consent_withdrawn", actor_id=user.id, ip_address=ip,
                      details={"note": "Voice embeddings deleted immediately."})
    await db.commit()
    return {
        "detail": "Consent withdrawn. All voice embeddings deleted.",
        "note": "You may set up a PIN or TOTP as an alternative verification method."
    }


@router.get("/export")
async def export_my_data(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return a JSON export of all personal data (DPDP right to access)."""
    consents_r = await db.execute(select(Consent).where(Consent.user_id == user.id))
    attendance_r = await db.execute(select(Attendance).where(Attendance.user_id == user.id))
    embeddings_r = await db.execute(select(Embedding).where(Embedding.user_id == user.id))

    return {
        "user": {
            "id": user.id, "username": user.username,
            "email": user.email, "full_name": user.full_name,
            "role": user.role.value, "department": user.department,
            "voice_registered": user.voice_registered,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
        "consents": [
            {"version": c.version, "given_at": c.given_at.isoformat(),
             "withdrawn_at": c.withdrawn_at.isoformat() if c.withdrawn_at else None}
            for c in consents_r.scalars().all()
        ],
        "embeddings_count": len(list(embeddings_r.scalars().all())),
        "note": "Raw voice audio is never stored. Only mathematical embeddings are kept.",
        "attendance_records": len(list(attendance_r.scalars().all())),
    }


@router.post("/run-retention")
async def trigger_retention(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    return await run_retention_cleanup(db, actor_id=actor.id)


@router.get("/consent/status")
async def consent_status(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Current consent text/version vs. what this user last agreed to."""
    from app.config.settings import get_config
    from app.db.models_security import ConsentPolicy
    current_version = get_config().get("enrollment", {}).get("consent_version", "1.0")
    policy = await db.get(ConsentPolicy, current_version)
    mine = (await db.execute(select(Consent).where(Consent.user_id == user.id).order_by(Consent.given_at.desc()))).scalars().all()
    active = next((c for c in mine if c.withdrawn_at is None), None)
    return {
        "current_version": current_version,
        "current_title": policy.title if policy else "Voice biometric processing consent",
        "current_body": policy.body if policy else None,
        "accepted_version": active.version if active else None,
        "needs_reconsent": bool(active and active.version != current_version),
        "history": [
            {
                "version": c.version,
                "given_at": c.given_at.isoformat() if c.given_at else None,
                "withdrawn_at": c.withdrawn_at.isoformat() if c.withdrawn_at else None,
            }
            for c in mine
        ],
    }


@router.post("/consent/accept")
async def consent_accept(request: Request, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Record agreement to the CURRENT consent version."""
    from app.config.settings import get_config
    version = get_config().get("enrollment", {}).get("consent_version", "1.0")
    ip = request.client.host if request.client else None
    db.add(Consent(user_id=user.id, version=version, purpose="Voice biometric processing for daily stand-ups", ip_address=ip))
    await write_audit(db, "consent_accepted", actor_id=user.id, request=request, details={"version": version})
    await db.commit()
    return {"detail": "Consent recorded.", "version": version}
