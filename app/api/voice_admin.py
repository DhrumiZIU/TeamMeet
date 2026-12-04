"""
app/api/voice_admin.py — Voice Lab (auto-registered by app/main.py). Admin-only, except the enrollment
quality check which any signed-in user may call.

  ASR model selector (tiny/base/small, CPU int8) + custom vocabulary + local-LLM flag (DB settings table)
  Calibration wizard: wraps scripts/calibrate.py + scripts/evaluate.py in a subprocess (argument list +
  timeout) → EER / FAR / FRR / DET curves + a threshold PROPOSAL (never auto-applied — the admin applies
  it through PATCH /settings, which is admin + step-up)
  Drift dashboard across users (app/services/drift.py)
  Enrollment quality coach: SNR / clipping / speech seconds / bandwidth for one sample (never persisted)
Every existing biometric gate is untouched; raw similarity scores are never produced here.
"""
from __future__ import annotations

import json
import os
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import ratelimit
from app.core.security.audit import write_audit
from app.core.security.auth import get_current_user, require_roles, require_step_up
from app.core.security.uploads import AUDIO_EXTS, check_audio_bytes, sanitize_display_name
from app.db.models import RoleEnum, User
from app.db.models_meetings import VoiceCalibrationRun
from app.db.session import AsyncSessionLocal, get_db
from app.services import whisper_service
from app.services.meetings import ollama_client, settings_store, voice_lab
from app.services.meetings.quality import analyze_sample
from app.services.work_summarizer import is_loopback_url, loopback_opener

router = APIRouter(prefix="/voice-admin", tags=["voice-admin"])

ADMIN = require_roles(RoleEnum.admin)
MAX_QUALITY_MB = 10


# ── ASR model + vocabulary + LLM flag ────────────────────────────────────────

async def _asr_view(db: AsyncSession) -> dict:
    admin = await settings_store.refresh_runtime(db)
    terms = await settings_store.team_and_project_terms(db)
    vocab = await settings_store.effective_vocabulary(db, admin)
    llm = ollama_client.ollama_settings()
    return {
        "status": whisper_service.asr_status(),
        "selected_model": admin["asr_model"] or None,
        "extra_terms": admin["extra_terms"],
        "auto_terms": terms,
        "effective_vocabulary": vocab,
        "initial_prompt_preview": whisper_service.build_vocab_prompt(vocab),
        "hotwords_preview": whisper_service.build_hotwords(vocab),
        "llm": {
            "enabled": settings_store.llm_enabled_effective(admin),
            "override": admin["llm_override"],
            "config_default": bool(settings_store.meetings_cfg().get("ollama_enabled", False)),
            "url": llm["url"], "model": llm["model"], "url_is_loopback": is_loopback_url(llm["url"]),
        },
    }


@router.get("/asr")
async def get_asr_settings(db: AsyncSession = Depends(get_db), admin: User = Depends(ADMIN)):
    return await _asr_view(db)


class AsrUpdate(BaseModel):
    asr_model: Optional[str] = Field(None, max_length=24)       # "" → config default (e.g. "large-v3-turbo")
    extra_terms: Optional[List[str]] = Field(None, max_length=200)
    llm_enabled: Optional[bool] = None


@router.put("/asr")
async def update_asr_settings(body: AsrUpdate, request: Request, db: AsyncSession = Depends(get_db),
                              admin: User = Depends(require_step_up(RoleEnum.admin))):
    if body.asr_model not in (None, "") and body.asr_model not in whisper_service.allowed_models():
        raise HTTPException(status_code=422, detail="asr_model must be one of " + ", ".join(whisper_service.allowed_models()))
    changed = await settings_store.save_admin_settings(db, body.asr_model, body.extra_terms, body.llm_enabled)
    await write_audit(db, "voice_asr_settings_changed", actor_id=admin.id, request=request, details=changed)
    await db.commit()
    return await _asr_view(db)


@router.post("/llm/test")
async def test_llm(request: Request, admin: User = Depends(ADMIN)):
    """Check the local Ollama endpoint (loopback only). Never contacts a non-loopback host."""
    s = ollama_client.ollama_settings()
    if not is_loopback_url(s["url"]):
        return {"reachable": False, "detail": "Refused: the Ollama URL is not a loopback address."}
    import urllib.request
    try:
        with loopback_opener().open(urllib.request.Request(f"{s['url']}/api/tags"), timeout=2.5) as r:  # nosec B310
            data = json.loads(r.read(500_000).decode("utf-8"))
        models = [m.get("name") for m in data.get("models", []) if isinstance(m, dict)][:20]
        return {"reachable": True, "models": models, "model_configured": s["model"],
                "model_available": s["model"] in models}
    except Exception as exc:
        return {"reachable": False, "detail": f"Not reachable ({type(exc).__name__}). The rule-based path is used."}


# ── Enrollment quality coach (any signed-in user) ─────────────────────────────

@router.post("/quality-check")
async def quality_check(request: Request, file: UploadFile = File(...), user: User = Depends(get_current_user)):
    """SNR, clipping ratio, speech seconds and bandwidth (+ tips) for one sample. Audio is not stored."""
    ratelimit.enforce(request, "voice_quality_check", subject=user.id)
    ext = os.path.splitext(sanitize_display_name(file.filename or ""))[1].lower()
    if ext not in AUDIO_EXTS:
        raise HTTPException(status_code=415, detail=f"File type {ext or '(none)'} is not allowed.")
    data = await file.read(MAX_QUALITY_MB * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(status_code=422, detail="Empty file.")
    check_audio_bytes(data, ext, MAX_QUALITY_MB)
    import asyncio
    try:
        return await asyncio.to_thread(analyze_sample, data, f"sample{ext}")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)[:200])
    finally:
        del data


# ── Calibration wizard ────────────────────────────────────────────────────────

@router.get("/datasets")
async def datasets(admin: User = Depends(ADMIN)):
    return {"root": os.path.relpath(str(voice_lab.dataset_root())), "datasets": voice_lab.list_datasets(),
            "layout": "<dataset>/<speaker>/*.wav (at least 2 speakers with 2+ files each)"}


class RunCreate(BaseModel):
    dataset: str = Field(..., max_length=64)
    kind: str = Field("both", pattern="^(calibrate|evaluate|both)$")


@router.post("/calibration/runs", status_code=202)
async def start_calibration(body: RunCreate, request: Request, db: AsyncSession = Depends(get_db),
                            admin: User = Depends(ADMIN)):
    ratelimit.enforce(request, "voice_calibration", subject=admin.id)
    path = voice_lab.resolve_dataset(body.dataset)
    running = (await db.execute(select(VoiceCalibrationRun.id).where(VoiceCalibrationRun.status == "running")
                                .limit(1))).scalar_one_or_none()
    if running:
        raise HTTPException(status_code=409, detail="A calibration run is already in progress.")
    run = VoiceCalibrationRun(kind=body.kind, dataset=body.dataset, status="running", started_by=admin.id)
    db.add(run)
    await db.flush()
    await write_audit(db, "voice_calibration_started", actor_id=admin.id, target_id=run.id, request=request,
                      details={"dataset": body.dataset, "kind": body.kind})
    await db.commit()
    voice_lab.start_run_task(run.id, path, body.kind, admin.id, AsyncSessionLocal)
    return voice_lab.run_to_dict(run)


@router.get("/calibration/runs")
async def list_runs(db: AsyncSession = Depends(get_db), admin: User = Depends(ADMIN)):
    rows = (await db.execute(select(VoiceCalibrationRun).order_by(VoiceCalibrationRun.started_at.desc()).limit(30))).scalars().all()
    return [voice_lab.run_to_dict(r, full=False) for r in rows]


@router.get("/calibration/runs/{run_id}")
async def get_run(run_id: str, db: AsyncSession = Depends(get_db), admin: User = Depends(ADMIN)):
    run = await db.get(VoiceCalibrationRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return voice_lab.run_to_dict(run)


# ── Drift dashboard ───────────────────────────────────────────────────────────

@router.get("/drift")
async def drift_dashboard(db: AsyncSession = Depends(get_db), admin: User = Depends(ADMIN)):
    return await voice_lab.drift_overview(db)
