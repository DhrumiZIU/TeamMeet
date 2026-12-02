"""
app/services/retention.py
Automated DPDP Act 2023 privacy retention enforcement:
  - Deletes expired audio replay fingerprints
  - Auto-deletes voice embeddings for deactivated users when privacy.auto_delete_on_deactivate is True
  - Deletes embeddings older than privacy.retention_days and resets voice_registered=False
"""
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security.audit import write_audit
from app.core.security.auth import ensure_utc, utcnow
from app.db.models import AudioFingerprint, Embedding, User


async def run_retention_cleanup(db: AsyncSession, actor_id: str | None = None) -> dict:
    cfg = get_config()["privacy"]
    retention_days = int(cfg.get("retention_days", 1095))
    auto_del_deactivated = bool(cfg.get("auto_delete_on_deactivate", True))
    now = utcnow()
    cutoff = now - timedelta(days=retention_days)

    # 1. Remove expired audio fingerprints
    fp_res = await db.execute(delete(AudioFingerprint).where(AudioFingerprint.expires_at < now))
    fps_deleted = int(fp_res.rowcount or 0)

    # 2. Remove voice embeddings of deactivated users
    deactivated_cleaned = 0
    if auto_del_deactivated:
        deact_users = (await db.execute(select(User).where(User.is_active == False, User.voice_registered == True))).scalars().all()
        for u in deact_users:
            await db.execute(delete(Embedding).where(Embedding.user_id == u.id))
            u.voice_registered = False
            u.enrollment_step = 0
            deactivated_cleaned += 1

    # 3. Remove embeddings older than retention_days
    old_embs = (await db.execute(select(Embedding).where(Embedding.created_at < cutoff))).scalars().all()
    affected_users = set()
    for e in old_embs:
        affected_users.add(e.user_id)
        await db.delete(e)

    for uid in affected_users:
        u = (await db.execute(select(User).where(User.id == uid))).scalar_one_or_none()
        if u:
            u.voice_registered = False
            u.enrollment_step = 0

    await write_audit(
        db,
        "privacy_retention_cleanup",
        actor_id=actor_id,
        details={
            "expired_fingerprints_deleted": fps_deleted,
            "deactivated_users_wiped": deactivated_cleaned,
            "expired_embeddings_deleted": len(old_embs),
        },
    )
    await db.commit()
    return {
        "expired_fingerprints_deleted": fps_deleted,
        "deactivated_users_wiped": deactivated_cleaned,
        "expired_embeddings_deleted": len(old_embs),
    }
