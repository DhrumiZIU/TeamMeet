"""
app/api/settings.py
Workspace & biometric configuration inspection (authenticated) and Admin policy tuning.
"""
import copy
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config, save_config
from app.core.security.audit import write_audit
from app.core.security.auth import get_current_user, require_roles
from app.db.models import RoleEnum, User
from app.db.session import get_db

router = APIRouter(prefix="/settings", tags=["settings"])

require_admin = require_roles(RoleEnum.admin)


class SettingsPatchBody(BaseModel):
    similarity_threshold: Optional[float] = Field(None, ge=0.25, le=0.95)
    step_up_threshold: Optional[float] = Field(None, ge=0.15, le=0.90)
    min_margin_vs_second_best: Optional[float] = Field(None, ge=0.0, le=0.35)
    asnorm_enabled: Optional[bool] = None
    antispoof_enabled: Optional[bool] = None
    high_risk_threshold: Optional[float] = Field(None, ge=0.35, le=0.98)
    challenge_expire_seconds: Optional[int] = Field(None, ge=15, le=180)
    adaptation_enabled: Optional[bool] = None
    ema_alpha: Optional[float] = Field(None, ge=0.01, le=0.25)
    retention_days: Optional[int] = Field(None, ge=30, le=3650)
    re_enrollment_months: Optional[int] = Field(None, ge=1, le=36)
    translate_non_english_to_english: Optional[bool] = None
    interrupt_alert_enabled: Optional[bool] = None
    ok_taskmeet_wake_enabled: Optional[bool] = None


def _public_settings_view(user: User) -> dict:
    cfg = get_config()
    return {
        "can_edit": user.role == RoleEnum.admin,
        "app": {
            "name": cfg["app"]["name"],
            "version": cfg["app"]["version"],
            "phase": cfg["app"]["phase"],
        },
        "embedding": {
            "primary_model": cfg["embedding"]["primary_model"],
            "model_version": cfg["embedding"]["model_version"],
            "fusion_enabled": cfg["embedding"]["fusion_enabled"],
            "fusion_model": cfg["embedding"]["fusion_model"],
        },
        "asr": {
            "whisper_model": cfg["asr"]["whisper_model"],
            "supported_languages": cfg["asr"]["supported_languages"],
            "translate_non_english_to_english": cfg["asr"]["translate_non_english_to_english"],
        },
        "matching": {
            "similarity_threshold": cfg["matching"]["similarity_threshold"],
            "step_up_threshold": cfg["matching"]["step_up_threshold"],
            "min_margin_vs_second_best": cfg["matching"]["min_margin_vs_second_best"],
            "min_speech_seconds_for_identify": cfg["matching"]["min_speech_seconds_for_identify"],
            "asnorm_enabled": cfg["matching"]["asnorm_enabled"],
        },
        "antispoof": {
            "enabled": cfg["antispoof"]["enabled"],
            "high_risk_threshold": cfg["antispoof"]["high_risk_threshold"],
            "low_risk_threshold": cfg["antispoof"]["low_risk_threshold"],
        },
        "liveness": {
            "challenge_expire_seconds": cfg["liveness"]["challenge_expire_seconds"],
            "challenge_languages": cfg["liveness"]["challenge_languages"],
            "replay_fingerprint_days": cfg["liveness"]["replay_fingerprint_days"],
        },
        "drift": {
            "adaptation_enabled": cfg["drift"]["adaptation_enabled"],
            "ema_alpha": cfg["drift"]["ema_alpha"],
            "max_updates_per_week": cfg["drift"]["max_updates_per_week"],
        },
        "enrollment": {
            "quality_threshold": cfg["enrollment"]["quality_threshold"],
            "re_enrollment_months": cfg["enrollment"]["re_enrollment_months"],
        },
        "privacy": {
            "retention_days": cfg["privacy"]["retention_days"],
            "auto_delete_on_deactivate": cfg["privacy"]["auto_delete_on_deactivate"],
        },
        "live": {
            "window_seconds": cfg.get("live", {}).get("window_seconds", 4.0),
            "max_recording_seconds": cfg.get("live", {}).get("max_recording_seconds", 300),
            "interrupt_alert_enabled": bool(cfg.get("live", {}).get("interrupt_alert_enabled", False)),
            "ok_taskmeet_wake_enabled": bool(cfg.get("live", {}).get("ok_taskmeet_wake_enabled", False)),
            "interrupt_voice_name": cfg.get("live", {}).get("interrupt_voice_name", "Flo (English (US))"),
        },
        "integrations": {
            "teams_configured": bool(cfg.get("integrations", {}).get("teams_webhook_url", "")),
            "teams_auto_broadcast": bool(cfg.get("integrations", {}).get("teams_auto_broadcast", False)),
        },
    }


@router.get("")
async def read_settings(current_user: User = Depends(get_current_user)):
    return _public_settings_view(current_user)


@router.patch("")
async def update_settings(
    request: Request,
    body: SettingsPatchBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    cfg = copy.deepcopy(get_config())
    changed: dict = {}

    updates = [
        ("matching", "similarity_threshold", body.similarity_threshold),
        ("matching", "step_up_threshold", body.step_up_threshold),
        ("matching", "min_margin_vs_second_best", body.min_margin_vs_second_best),
        ("matching", "asnorm_enabled", body.asnorm_enabled),
        ("antispoof", "enabled", body.antispoof_enabled),
        ("antispoof", "high_risk_threshold", body.high_risk_threshold),
        ("liveness", "challenge_expire_seconds", body.challenge_expire_seconds),
        ("drift", "adaptation_enabled", body.adaptation_enabled),
        ("drift", "ema_alpha", body.ema_alpha),
        ("privacy", "retention_days", body.retention_days),
        ("enrollment", "re_enrollment_months", body.re_enrollment_months),
        ("asr", "translate_non_english_to_english", body.translate_non_english_to_english),
        ("live", "interrupt_alert_enabled", body.interrupt_alert_enabled),
        ("live", "ok_taskmeet_wake_enabled", body.ok_taskmeet_wake_enabled),
    ]
    for section, key, val in updates:
        cfg.setdefault(section, {})
        if val is not None and cfg[section].get(key) != val:
            cfg[section][key] = val
            changed[f"{section}.{key}"] = val

    if changed:
        save_config(cfg)
        await write_audit(
            db,
            "system_settings_updated",
            actor_id=admin.id,
            details=changed,
            ip_address=request.client.host if request.client else None,
        )
        await db.commit()

    return _public_settings_view(admin)
