"""
app/services/drift.py
Safe exponential moving average (EMA) voice drift adaptation, weekly cap enforcement,
template version rollback, model_version mismatch checks, and 6-month / high-FRR reminders.
"""
import json
from datetime import timedelta
from typing import Optional

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.embedding.embedder import l2_normalize
from app.core.embedding.template_manager import encrypted_blob_to_vec, vec_to_encrypted_blob
from app.core.matching.decision import DecisionResult
from app.core.security.audit import write_audit
from app.core.security.auth import ensure_utc, utcnow
from app.db.models import AuditLog, Embedding, TemplateHistory, User


async def maybe_adapt_template(
    db: AsyncSession,
    user_id: str,
    probe_vec: np.ndarray,
    decision: DecisionResult,
    quality_score: float,
) -> bool:
    """
    Adapt user's centroid via slow EMA ONLY when:
    - drift.adaptation_enabled is True
    - user.voice_frozen is False
    - decision == ACCEPT, liveness_ok, spoof_risk < low_risk_threshold
    - final_score >= min_score_for_adapt AND quality >= min_quality_for_adapt
    - weekly adaptation updates < max_updates_per_week
    Returns True if template updated.
    """
    cfg = get_config()
    d_cfg = cfg.get("drift", {})
    a_cfg = cfg.get("antispoof", {})
    mver = cfg["embedding"]["model_version"]

    if not d_cfg.get("adaptation_enabled", True):
        return False
    if decision.decision != "ACCEPT" or not decision.liveness_ok:
        return False
    if decision.spoof_risk >= float(a_cfg.get("low_risk_threshold", 0.35)):
        return False
    if decision.final_score < float(d_cfg.get("min_score_for_adapt", 0.85)):
        return False
    if quality_score < float(d_cfg.get("min_quality_for_adapt", 70.0)):
        return False

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user or user.voice_frozen:
        return False

    # Enforce weekly update cap
    week_ago = utcnow() - timedelta(days=7)
    hist_rows = (
        await db.execute(
            select(TemplateHistory).where(
                TemplateHistory.user_id == user_id,
                TemplateHistory.reason == "drift_ema",
                TemplateHistory.created_at >= week_ago,
            )
        )
    ).scalars().all()
    if len(hist_rows) >= int(d_cfg.get("max_updates_per_week", 3)):
        return False

    centroid_row = (
        await db.execute(
            select(Embedding).where(
                Embedding.user_id == user_id,
                Embedding.is_centroid == True,
                Embedding.model_version == mver,
            )
        )
    ).scalar_one_or_none()
    if not centroid_row:
        return False

    old_vec = encrypted_blob_to_vec(centroid_row.embedding_blob)
    if old_vec is None:
        return False

    alpha = float(d_cfg.get("ema_alpha", 0.05))
    new_vec = l2_normalize((1.0 - alpha) * old_vec + alpha * l2_normalize(probe_vec))
    new_blob = vec_to_encrypted_blob(new_vec)

    max_ver = (
        await db.execute(
            select(TemplateHistory.version)
            .where(TemplateHistory.user_id == user_id)
            .order_by(TemplateHistory.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none() or centroid_row.version
    next_ver = int(max_ver) + 1

    centroid_row.embedding_blob = new_blob
    centroid_row.version = next_ver
    db.add(
        TemplateHistory(
            user_id=user_id,
            version=next_ver,
            centroid_blob=new_blob,
            model_version=mver,
            reason="drift_ema",
        )
    )
    await write_audit(
        db,
        "voice_template_adapted",
        actor_id=user_id,
        target_id=user_id,
        details={"new_version": next_ver, "alpha": alpha, "score": decision.final_score},
    )
    return True


async def rollback_template(
    db: AsyncSession,
    user_id: str,
    target_version: int,
    actor_id: str,
) -> int:
    """Restore a user's active centroid to a prior TemplateHistory version."""
    mver = get_config()["embedding"]["model_version"]
    hist = (
        await db.execute(
            select(TemplateHistory).where(
                TemplateHistory.user_id == user_id,
                TemplateHistory.version == target_version,
            )
        )
    ).scalar_one_or_none()
    if not hist:
        raise ValueError(f"Template version {target_version} not found.")

    centroid_rows = (
        await db.execute(
            select(Embedding).where(Embedding.user_id == user_id, Embedding.is_centroid == True)
        )
    ).scalars().all()
    for cr in centroid_rows:
        await db.delete(cr)

    db.add(
        Embedding(
            user_id=user_id,
            embedding_blob=hist.centroid_blob,
            model_version=hist.model_version or mver,
            is_centroid=True,
            version=target_version,
        )
    )
    await write_audit(
        db,
        "voice_template_rollback",
        actor_id=actor_id,
        target_id=user_id,
        details={"restored_version": target_version},
    )
    return target_version


async def get_user_drift_health(db: AsyncSession, user: User) -> dict:
    """
    Evaluate whether user needs re-enrollment due to:
    1. Model version mismatch
    2. Age > re_enrollment_months (default 6 months)
    3. Elevated false-reject rate in recent verification attempts
    """
    cfg = get_config()
    expected_mver = cfg["embedding"]["model_version"]
    months = int(cfg["enrollment"].get("re_enrollment_months", 6))

    centroid = (
        await db.execute(
            select(Embedding).where(Embedding.user_id == user.id, Embedding.is_centroid == True)
        )
    ).scalar_one_or_none()

    model_mismatch = bool(user.voice_registered and centroid and centroid.model_version != expected_mver)

    overdue_age = False
    if user.voice_registered and user.last_re_enroll_at:
        age_days = (utcnow() - ensure_utc(user.last_re_enroll_at)).days
        overdue_age = age_days > (months * 30)

    # Estimate recent FRR for user (last 30 verify/attendance audits)
    logs = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.target_id == user.id, AuditLog.action.in_(["speaker_verify", "speaker_identify"]))
            .order_by(AuditLog.id.desc())
            .limit(30)
        )
    ).scalars().all()
    rejects = 0
    for row in logs:
        try:
            det = json.loads(row.details or "{}")
            if det.get("decision") in ("REJECT", "STEP_UP"):
                rejects += 1
        except Exception:
            pass
    frr = round(rejects / len(logs), 3) if logs else 0.0
    high_frr = len(logs) >= 5 and frr > 0.35

    history_rows = (
        await db.execute(
            select(TemplateHistory)
            .where(TemplateHistory.user_id == user.id)
            .order_by(TemplateHistory.version.desc())
            .limit(10)
        )
    ).scalars().all()

    return {
        "user_id": user.id,
        "voice_registered": user.voice_registered,
        "voice_frozen": user.voice_frozen,
        "current_version": centroid.version if centroid else 0,
        "model_version": centroid.model_version if centroid else None,
        "model_mismatch": model_mismatch,
        "overdue_re_enrollment": overdue_age,
        "recent_reject_ratio": frr,
        "high_frr_alert": high_frr,
        "needs_re_enrollment": bool(model_mismatch or overdue_age or high_frr),
        "versions": [
            {
                "version": h.version,
                "reason": h.reason,
                "model_version": h.model_version,
                "created_at": h.created_at.isoformat() if h.created_at else None,
            }
            for h in history_rows
        ],
    }
