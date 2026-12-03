"""
app/api/enroll.py
Phase 2-upgraded voice enrollment API:
  POST /enroll/consent    - record explicit versioned DPDP consent
  POST /enroll/sample     - audio decode + Silero VAD + quality gate + ECAPA-TDNN + consistency check + Fernet encrypt
  POST /enroll/complete   - compute encrypted L2 centroid + TemplateHistory + set voice_registered=True
  POST /me/re-record      - wipe embeddings (password required) and restart enrollment
  POST /me/add-samples    - multi-condition extra enrollment sample + recompute centroid
  POST /enroll/non-voice  - non-voice PIN/TOTP alternative
"""
import json
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config, get_device_threshold
from app.core.audio.preprocess import process_audio_bytes
from app.core.embedding.embedder import check_sample_consistency, extract_embedding
from app.core.embedding.template_manager import (
    get_user_sample_vectors,
    recompute_and_save_centroid,
    save_sample_embedding,
)
from app.core.security.audit import write_audit
from app.core.security.auth import (
    generate_totp_secret,
    get_current_user,
    get_totp_uri,
    hash_password,
    utcnow,
    verify_password,
)
from app.core.security.crypto import encrypt_str
from app.db.models import Consent, DeviceProfile, Embedding, User
from app.db.session import get_db

ENROLLMENT_SENTENCES = [
    "The quick brown fox jumps over the lazy dog near the river bank, and the clear morning air helps me speak every word distinctly for my voice profile.",
    "My voice is my password. I am recording this clear sample today so the employee management system can verify my identity accurately and securely.",
    "Voice identification helps keep our workplace organized, safe, and efficient during our daily team stand-ups and project updates.",
    "I am speaking naturally into my microphone in a quiet room so my acoustic features are captured cleanly across different vowels and consonants.",
    "Good morning team! Today I completed my assigned work, reviewed pending deliverables, and confirmed my plans for tomorrow through voice enrollment.",
]

router = APIRouter(tags=["enrollment"])


class ConsentBody(BaseModel):
    agreed: bool
    version: Optional[str] = None
    user_agent: Optional[str] = None
    device_info: Optional[dict] = None


class EnrollSampleResponse(BaseModel):
    sample_index: int
    total_required: int
    quality_score: float
    quality_ok: bool
    speech_seconds: float
    snr_db: float
    consistency_score: float
    reason: Optional[str]
    reason_codes: list[str]
    next_sentence: Optional[str]


class EnrollCompleteResponse(BaseModel):
    voice_registered: bool
    model_version: str
    message: str


class NonVoiceBody(BaseModel):
    method: str
    pin: Optional[str] = None


def _parse_device_key(device_info_str: Optional[str]) -> Optional[str]:
    if not device_info_str:
        return None
    try:
        d = json.loads(device_info_str)
        return str(d.get("mic_label") or d.get("device_id") or "default")[:128]
    except Exception:
        return None


async def _record_device_profile(db: AsyncSession, device_info_str: Optional[str]) -> Optional[str]:
    if not device_info_str:
        return None
    try:
        d = json.loads(device_info_str)
    except Exception:
        return None
    fp = str(d.get("device_id") or d.get("mic_label") or d.get("browser") or "default")[:250]
    existing = (await db.execute(select(DeviceProfile).where(DeviceProfile.fingerprint == fp))).scalar_one_or_none()
    if not existing:
        db.add(
            DeviceProfile(
                fingerprint=fp,
                browser=str(d.get("browser", ""))[:128],
                mic_label=str(d.get("mic_label", ""))[:255],
                sample_rate=int(d["sample_rate"]) if d.get("sample_rate") else None,
            )
        )
    return fp


@router.post("/enroll/consent", status_code=200)
async def record_consent(
    request: Request,
    body: ConsentBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    cfg = get_config()["enrollment"]
    version = body.version or cfg["consent_version"]
    if not body.agreed:
        raise HTTPException(status_code=400, detail="Consent must be explicitly agreed.")

    if user.voice_registered:
        return {"detail": "Already enrolled.", "first_sentence": ENROLLMENT_SENTENCES[0]}

    ip = request.client.host if request.client else None
    # Idempotent: re-opening the enrollment page (refresh, retry, re-record) must not stack
    # duplicate active consent rows — that used to crash /enroll/sample with a 500.
    active = (
        await db.execute(
            select(Consent).where(Consent.user_id == user.id, Consent.withdrawn_at == None).limit(1)
        )
    ).scalars().first()
    if active is not None and active.version == version:
        return {"detail": "Consent recorded.", "first_sentence": ENROLLMENT_SENTENCES[0]}

    consent = Consent(
        user_id=user.id,
        version=version,
        purpose="Voice identity verification and daily work summaries for TaskMeet.",
        ip_address=ip,
        user_agent=body.user_agent,
    )
    db.add(consent)
    await write_audit(db, "consent_given", actor_id=user.id, details={"version": version}, ip_address=ip)
    await db.commit()
    return {"detail": "Consent recorded.", "first_sentence": ENROLLMENT_SENTENCES[0]}


@router.post("/enroll/sample", response_model=EnrollSampleResponse)
async def upload_sample(
    request: Request,
    file: UploadFile = File(...),
    sample_index: int = Form(...),
    device_info: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """
    Process one voice enrollment sample through the real audio + VAD + Quality + ECAPA pipeline.
    Rejects poor quality or inconsistent samples cleanly; stores Fernet-encrypted embeddings.
    """
    cfg = get_config()
    e_cfg = cfg["enrollment"]
    required_samples = int(e_cfg["required_samples"])
    total_samples = required_samples + int(e_cfg["challenge_samples"])
    max_upload_mb = int(cfg["app"]["upload_size_limit_mb"])
    mver = cfg["embedding"]["model_version"]

    consent_res = await db.execute(
        select(Consent.id).where(Consent.user_id == user.id, Consent.withdrawn_at == None).limit(1)
    )
    if consent_res.first() is None:
        raise HTTPException(status_code=403, detail="Consent required before enrollment.")

    if user.voice_registered:
        raise HTTPException(status_code=400, detail="Voice already enrolled. Use /me/add-samples.")

    if sample_index < 0 or sample_index >= total_samples:
        raise HTTPException(status_code=400, detail=f"sample_index must be 0–{total_samples - 1}")

    content = await file.read()
    if len(content) > max_upload_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio file too large.")

    device_key = _parse_device_key(device_info)
    dev_th = get_device_threshold(device_key)

    min_sec = min(float(e_cfg["min_speech_seconds"]), 2.5) if sample_index >= required_samples else float(e_cfg["min_speech_seconds"])
    try:
        prep = process_audio_bytes(
            content,
            filename=file.filename or "sample.webm",
            min_speech_seconds=min_sec,
            quality_threshold=float(dev_th["quality_min"]),
        )
    except ValueError as exc:
        return EnrollSampleResponse(
            sample_index=sample_index,
            total_required=total_samples,
            quality_score=0.0,
            quality_ok=False,
            speech_seconds=0.0,
            snr_db=0.0,
            consistency_score=0.0,
            reason=str(exc),
            reason_codes=["DECODE_FAILED"],
            next_sentence=None,
        )

    if not prep.quality.ok:
        return EnrollSampleResponse(
            sample_index=sample_index,
            total_required=total_samples,
            quality_score=prep.quality.score,
            quality_ok=False,
            speech_seconds=prep.quality.speech_seconds,
            snr_db=prep.quality.snr_db,
            consistency_score=0.0,
            reason=prep.quality.human_message,
            reason_codes=prep.quality.reason_codes,
            next_sentence=None,
        )

    # Extract L2-normalized ECAPA-TDNN embedding and verify single-speaker internal consistency
    emb_res = extract_embedding(prep.speech_audio, sr=prep.sample_rate)
    min_split_enroll = float(e_cfg.get("min_sample_split_consistency", 0.38))
    if emb_res.split_consistency < min_split_enroll:
        return EnrollSampleResponse(
            sample_index=sample_index,
            total_required=total_samples,
            quality_score=prep.quality.score,
            quality_ok=False,
            speech_seconds=prep.quality.speech_seconds,
            snr_db=prep.quality.snr_db,
            consistency_score=emb_res.split_consistency,
            reason="Multiple speakers or unstable background noise detected in this sample. Please record alone in a quiet spot.",
            reason_codes=["INCONSISTENT_VOICE", "MIXED_SPEECH"],
            next_sentence=None,
        )

    # Intra-user consistency check against earlier samples (excluding same sample_index if re-recorded)
    prev_rows = (
        await db.execute(
            select(Embedding).where(
                Embedding.user_id == user.id,
                Embedding.is_centroid == False,
                Embedding.sample_index != sample_index,
                Embedding.model_version == mver,
            )
        )
    ).scalars().all()
    from app.core.embedding.template_manager import encrypted_blob_to_vec
    prev_vecs = [v for row in prev_rows if (v := encrypted_blob_to_vec(row.embedding_blob)) is not None]

    consistent, cons_score = check_sample_consistency(emb_res.vector, prev_vecs)
    if not consistent:
        return EnrollSampleResponse(
            sample_index=sample_index,
            total_required=total_samples,
            quality_score=prep.quality.score,
            quality_ok=False,
            speech_seconds=prep.quality.speech_seconds,
            snr_db=prep.quality.snr_db,
            consistency_score=cons_score,
            reason=f"Voice did not match your earlier samples (similarity {cons_score:.2f}). Please speak naturally in the same room.",
            reason_codes=["INCONSISTENT_VOICE"],
            next_sentence=None,
        )

    # Replace previous attempt at this sample_index if re-recorded
    dup_rows = (
        await db.execute(
            select(Embedding).where(
                Embedding.user_id == user.id,
                Embedding.is_centroid == False,
                Embedding.sample_index == sample_index,
            )
        )
    ).scalars().all()
    for d in dup_rows:
        await db.delete(d)

    await _record_device_profile(db, device_info)
    await save_sample_embedding(
        db=db,
        user_id=user.id,
        vector=emb_res.vector,
        sample_index=sample_index,
        quality_score=prep.quality.score,
        model_version=emb_res.model_version,
        device_profile=device_info,
    )

    user.enrollment_step = max(user.enrollment_step, sample_index + 1)
    await write_audit(
        db,
        "enroll_sample_accepted",
        actor_id=user.id,
        details={
            "sample_index": sample_index,
            "quality": prep.quality.score,
            "speech_sec": prep.quality.speech_seconds,
            "consistency": cons_score,
            "model_version": emb_res.model_version,
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    next_sentence = None
    if sample_index + 1 < required_samples:
        next_sentence = ENROLLMENT_SENTENCES[sample_index + 1]
    elif sample_index + 1 == required_samples:
        next_sentence = "CHALLENGE"

    return EnrollSampleResponse(
        sample_index=sample_index,
        total_required=total_samples,
        quality_score=prep.quality.score,
        quality_ok=True,
        speech_seconds=prep.quality.speech_seconds,
        snr_db=prep.quality.snr_db,
        consistency_score=cons_score,
        reason=None,
        reason_codes=[],
        next_sentence=next_sentence,
    )


@router.post("/enroll/complete", response_model=EnrollCompleteResponse)
async def complete_enrollment(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Compute encrypted L2-normalized centroid after all required samples and unlock account."""
    cfg = get_config()
    e_cfg = cfg["enrollment"]
    total_samples = int(e_cfg["required_samples"]) + int(e_cfg["challenge_samples"])
    mver = cfg["embedding"]["model_version"]

    vecs = await get_user_sample_vectors(db, user.id, model_version=mver)
    if len(vecs) < total_samples:
        raise HTTPException(
            status_code=400,
            detail=f"Need {total_samples} valid voice samples with {mver}, have {len(vecs)}.",
        )

    await recompute_and_save_centroid(db, user.id, model_version=mver, reason="initial_enrollment")
    user.voice_registered = True
    user.non_voice_method = None
    user.enrollment_step = total_samples
    user.last_re_enroll_at = utcnow()
    user.non_voice_method = None  # clear PIN fallback once real voice is enrolled

    await write_audit(
        db,
        "enrollment_complete",
        actor_id=user.id,
        details={"samples_count": len(vecs), "model_version": mver},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    return EnrollCompleteResponse(
        voice_registered=True,
        model_version=mver,
        message="Voice enrollment complete! You can now access the full application.",
    )


@router.post("/me/re-record")
async def re_record(
    request: Request,
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Wipe existing embeddings and restart enrollment (password required)."""
    if not verify_password(password, user.hashed_password):
        raise HTTPException(status_code=403, detail="Incorrect password")

    result = await db.execute(select(Embedding).where(Embedding.user_id == user.id))
    for emb in result.scalars().all():
        await db.delete(emb)

    user.voice_registered = False
    user.enrollment_step = 0

    await write_audit(
        db,
        "re_record_started",
        actor_id=user.id,
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {
        "detail": "Enrollment reset. Please re-record your voice samples.",
        "first_sentence": ENROLLMENT_SENTENCES[0],
    }


@router.post("/me/add-samples")
async def add_samples(
    request: Request,
    file: UploadFile = File(...),
    device_info: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Add an extra voice sample from a new device/environment and recompute centroid."""
    if not user.voice_registered:
        raise HTTPException(status_code=400, detail="Complete initial enrollment first.")

    cfg = get_config()
    content = await file.read()
    if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio file too large.")

    prep = process_audio_bytes(
        content,
        filename=file.filename or "extra.webm",
        min_speech_seconds=float(cfg["enrollment"]["min_speech_seconds"]),
    )
    if not prep.quality.ok:
        raise HTTPException(status_code=422, detail=prep.quality.human_message)

    emb_res = extract_embedding(prep.speech_audio, sr=prep.sample_rate)
    await _record_device_profile(db, device_info)
    await save_sample_embedding(
        db=db,
        user_id=user.id,
        vector=emb_res.vector,
        sample_index=None,
        quality_score=prep.quality.score,
        model_version=emb_res.model_version,
        device_profile=device_info,
    )
    await db.flush()
    await recompute_and_save_centroid(db, user.id, model_version=emb_res.model_version, reason="add_samples")

    await write_audit(
        db,
        "sample_added_and_centroid_updated",
        actor_id=user.id,
        details={"quality": prep.quality.score},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"detail": "Sample accepted and voice centroid updated.", "quality_score": prep.quality.score}


@router.post("/enroll/non-voice")
async def set_non_voice(
    request: Request,
    body: NonVoiceBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Allow user to skip/defer voice enrollment now (or configure legacy PIN/TOTP backup)."""
    if body.method in ("deferred", "skip"):
        user.non_voice_method = "deferred"
        user.voice_registered = False
    elif body.method == "pin":
        if not body.pin or len(body.pin) < 6:
            raise HTTPException(status_code=422, detail="PIN must be at least 6 digits.")
        user.pin_hash = hash_password(body.pin)
        user.non_voice_method = "pin"
        user.voice_registered = True
    elif body.method == "totp":
        secret = generate_totp_secret()
        user.totp_secret = encrypt_str(secret)
        user.totp_enabled = True
        user.non_voice_method = "totp"
        user.voice_registered = True
        await write_audit(
            db,
            "non_voice_totp_setup",
            actor_id=user.id,
            ip_address=request.client.host if request.client else None,
        )
        await db.commit()
        uri = get_totp_uri(secret, user.username)
        return {
            "detail": "TOTP set up.",
            "totp_uri": uri,
            "note": "Scan QR code with your authenticator app.",
        }
    else:
        raise HTTPException(status_code=422, detail="method must be 'deferred', 'pin', or 'totp'")

    await write_audit(
        db,
        "non_voice_method_set",
        actor_id=user.id,
        details={"method": body.method},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"detail": f"Non-voice method '{body.method}' configured.", "voice_registered": bool(user.voice_registered)}
