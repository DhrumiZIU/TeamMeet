"""
app/api/identify.py
Speaker identification (1:N), verification (1:1), and conversational
multilingual (English / Hindi / Gujarati -> English) voice summary & auto-task assignment.
"""
import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config, get_strings
from app.core.audio.preprocess import process_audio_bytes
from app.core.embedding.embedder import extract_embedding
from app.core.embedding.template_manager import load_enrolled_templates
from app.core.matching.asnorm import apply_asnorm_to_candidates
from app.core.matching.decision import UNKNOWN_PROMPT_EN, decide_conversational_speaker, decide_identification, decide_verification
from app.core.matching.scoring import score_all_templates
from app.core.security.antispoof import evaluate_spoof_risk
from app.core.security.audit import write_audit
from app.core.security.auth import require_enrolled, utcnow
from app.core.security.liveness import verify_challenge_audio
from app.core.security.replay import check_and_register_replay
from app.db.models import MeetingSummary, RoleEnum, SpoofEvent, Task, User
from app.db.session import get_db
from app.services.drift import maybe_adapt_template
from app.services.notifications import push_notification
from app.services.whisper_service import transcribe_to_english
from app.services.work_summarizer import (
    extract_spoken_name_candidate,
    match_user_by_spoken_name,
    summarize_work_update,
)
from pydantic import BaseModel

router = APIRouter(tags=["identification"])

# Short-lived in-memory buffer ONLY for text transcript when clarifying an unknown speaker (never stores raw audio)
_PENDING_CLARIFICATIONS: Dict[str, dict] = {}
_PENDING_TTL_SECONDS = 300


def _prune_pending():
    now = time.time()
    expired = [k for k, v in _PENDING_CLARIFICATIONS.items() if v["expires_at"] < now]
    for k in expired:
        _PENDING_CLARIFICATIONS.pop(k, None)


def _language_label(code: str) -> str:
    return {"en": "English", "hi": "Hindi", "gu": "Gujarati"}.get(code, code.upper())


async def _persist_summary_and_tasks(
    db: AsyncSession,
    target_user: User,
    actor_user: User,
    english_text: str,
    detected_lang: str,
    speaker_confidence: float,
    resolution_method: str,
    as_draft: bool = False,
) -> dict:
    """Summarize English-translated text and automatically assign/stage tasks to target_user."""
    work = summarize_work_update(english_text, speaker_name=target_user.full_name)

    summary_row = MeetingSummary(
        user_id=target_user.id,
        source_language=detected_lang,
        transcript=english_text,
        summary=work.english_summary,
        completed_work=json.dumps(work.completed_work),
        pending_work=json.dumps(work.pending_work),
        tomorrow_plan=json.dumps(work.tomorrow_plan),
        blockers=json.dumps(work.blockers),
        speaker_confidence=speaker_confidence,
        resolution_method=resolution_method,
        model_used=f"whisper+{work.summarizer_used}",
        approved_by_employee=(actor_user.id == target_user.id and not bool(work.follow_up_questions)),
        follow_up_questions=json.dumps(work.follow_up_questions),
    )
    db.add(summary_row)
    await db.flush()

    # Update opt-in standup streak for on-time updates
    if getattr(target_user, "streak_opt_in", True):
        target_user.streak_count = int(getattr(target_user, "streak_count", 0) or 0) + 1
        target_user.longest_streak = max(
            int(getattr(target_user, "longest_streak", 0) or 0),
            target_user.streak_count,
        )

    now = utcnow()
    wf_state = "Draft" if as_draft else "Sent"
    assigned_tasks = []
    active_users_cache: Optional[List[User]] = None
    can_reassign = actor_user.role in (RoleEnum.admin, RoleEnum.manager, RoleEnum.sub_manager)
    for item in work.tasks:
        task_assignee = target_user
        if can_reassign and getattr(item, "assignee_name", None):
            if active_users_cache is None:
                active_users_cache = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
            matched_u = match_user_by_spoken_name(item.assignee_name, active_users_cache)
            if matched_u and (actor_user.role != RoleEnum.sub_manager or matched_u.department == actor_user.department):
                task_assignee = matched_u
        t = Task(
            title=item.title,
            description=work.english_summary,
            project=item.project,
            assignee_id=task_assignee.id,
            created_by=actor_user.id,
            priority=item.priority,
            status=item.status,
            deadline=now + timedelta(days=item.deadline_days),
            notes=item.notes,
            workflow_state=wf_state,
            checked=False,
            broadcast_at=None if as_draft else now,
            complexity=item.complexity,
            estimated_hours=round(item.estimated_minutes / 60.0, 2),
            logged_minutes=item.estimated_minutes if item.status == "Completed" else 0.0,
        )
        db.add(t)
        await db.flush()
        assigned_tasks.append({
            "id": t.id,
            "title": t.title,
            "status": t.status,
            "priority": t.priority,
            "project": t.project,
            "workflow_state": t.workflow_state,
            "complexity": t.complexity,
            "estimated_hours": t.estimated_hours,
            "deadline": t.deadline.isoformat() if t.deadline else None,
            "assignee_id": task_assignee.id,
            "assignee_name": task_assignee.full_name,
        })
        if not as_draft and t.status != "Completed":
            await push_notification(
                db,
                task_assignee.id,
                f"Voice Task Assigned: {t.title[:36]}",
                f"From {actor_user.full_name} ({t.priority} priority): Open My Work Tasks to Accept.",
                category="task_sent",
                link_section="tasks",
            )

    # Alert supervisors immediately when blockers are raised
    if work.blockers:
        sups = list(
            (await db.execute(
                select(User).where(
                    User.is_active == True,
                    User.role.in_([RoleEnum.manager, RoleEnum.sub_manager]),
                )
            )).scalars().all()
        )
        for sup in sups:
            if sup.role == RoleEnum.sub_manager and (sup.department or "").lower() != (target_user.department or "").lower():
                continue
            await push_notification(
                db,
                sup.id,
                f"Blocker Reported by {target_user.full_name}",
                "; ".join(work.blockers[:2]),
                category="blocker_escalation",
                link_section="summaries",
            )

    return {
        "summary_id": summary_row.id,
        "english_summary": work.english_summary,
        "english_transcript": english_text,
        "source_language_code": detected_lang,
        "source_language": _language_label(detected_lang),
        "completed_work": work.completed_work,
        "pending_work": work.pending_work,
        "tomorrow_plan": work.tomorrow_plan,
        "completed_work_details": getattr(work, "completed_work_details", []),
        "pending_work_details": getattr(work, "pending_work_details", []),
        "tomorrow_plan_details": getattr(work, "tomorrow_plan_details", []),
        "blockers": work.blockers,
        "follow_up_questions": work.follow_up_questions,
        "voice_commands_detected": work.voice_commands_detected,
        "approved_by_employee": summary_row.approved_by_employee,
        "staged_as_draft": as_draft,
        "identity_confirmation_note": "Voice likelihood checked; review & approve your AI summary to confirm report accuracy.",
        "assigned_tasks": assigned_tasks,
    }


@router.post("/identify")
async def identify_speaker(
    request: Request,
    file: UploadFile = File(...),
    device_key: Optional[str] = Form(None),
    language: Optional[str] = Form("en"),
    check_replay: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """1:N speaker identification with AS-Norm and explainability reason codes."""
    t0 = time.perf_counter()
    cfg = get_config()
    content = await file.read()
    if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio file too large.")

    # NOTE: audio decode, VAD, ECAPA and Whisper are heavy CPU work. Run on a worker thread —
    # calling them directly here blocks the single uvicorn event loop, so a voice upload froze
    # every other request (health checks, polling, other users) for as long as it took. That was
    # tolerable with the small `base` model and is not with large-v3-turbo, where it is 10-15 s.
    try:
        prep = await asyncio.to_thread(
            process_audio_bytes,
            content,
            file.filename or "identify.webm",
            float(cfg["matching"]["min_speech_seconds_for_identify"]),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    min_sec = float(cfg["matching"]["min_speech_seconds_for_identify"])
    if prep.quality.speech_seconds < min_sec or "SILENCE_ONLY" in prep.quality.reason_codes:
        decision = decide_identification([], prep.quality, device_key=device_key, lang=language or "en")
        return {
            "decision": decision.decision,
            "identified": False,
            "confidence_pct": 0.0,
            "quality_score": prep.quality.score,
            "speech_seconds": prep.quality.speech_seconds,
            "reason_codes": decision.reason_codes,
            "message": decision.message,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    is_replay = False
    if check_replay:
        rep = await check_and_register_replay(db, prep.raw_audio, user_id=current_user.id, sr=prep.sample_rate)
        is_replay = rep.is_replay

    spoof_res = evaluate_spoof_risk(prep.raw_audio, prep.speech_audio, sr=prep.sample_rate, is_replay=is_replay)

    emb = await asyncio.to_thread(extract_embedding, prep.speech_audio, prep.sample_rate)
    templates = await load_enrolled_templates(db, expected_model_version=emb.model_version)
    candidates = score_all_templates(emb.vector, templates)
    candidates = apply_asnorm_to_candidates(emb.vector, candidates)

    decision = decide_identification(
        candidates=candidates,
        quality=prep.quality,
        device_key=device_key,
        spoof_risk=spoof_res.spoof_risk,
        lang=language or "en",
        probe_consistency=emb.split_consistency,
    )

    if spoof_res.risk_level in ("MEDIUM", "HIGH") and not is_replay:
        db.add(
            SpoofEvent(
                user_id=decision.matched_user_id or current_user.id,
                spoof_type="synthetic_or_acoustic",
                spoof_score=spoof_res.spoof_risk,
                details=json.dumps({"triggers": spoof_res.triggers, "endpoint": "/identify"}),
            )
        )

    await write_audit(
        db,
        "speaker_identify",
        actor_id=current_user.id,
        target_id=decision.matched_user_id,
        details={
            "decision": decision.decision,
            "final_score": decision.final_score,
            "raw_score": decision.raw_score,
            "asnorm_z": decision.asnorm_z,
            "margin": decision.margin,
            "quality": decision.quality_score,
            "reasons": decision.reason_codes,
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    return {
        "decision": decision.decision,
        "identified": decision.identified,
        "user": {
            "id": decision.matched_user_id,
            "username": decision.matched_username,
            "full_name": decision.matched_full_name,
        } if decision.matched_user_id else None,
        "confidence_pct": decision.confidence_pct,
        "final_score": decision.final_score,
        "raw_score": decision.raw_score,
        "asnorm_z": decision.asnorm_z,
        "margin": decision.margin,
        "threshold_used": decision.threshold_used,
        "quality_score": decision.quality_score,
        "speech_seconds": prep.quality.speech_seconds,
        "spoof_risk": spoof_res.spoof_risk,
        "spoof_level": spoof_res.risk_level,
        "reason_codes": decision.reason_codes,
        "message": decision.message,
        "spoken_prompt": decision.spoken_prompt,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


@router.post("/verify")
async def verify_speaker(
    request: Request,
    file: UploadFile = File(...),
    user_id: Optional[str] = Form(None),
    device_key: Optional[str] = Form(None),
    language: Optional[str] = Form("en"),
    challenge_id: Optional[str] = Form(None),
    check_replay: bool = Form(True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """1:1 speaker verification against claimed user_id (defaults to current_user)."""
    t0 = time.perf_counter()
    target_uid = user_id or current_user.id
    if target_uid != current_user.id and current_user.role not in (RoleEnum.manager, RoleEnum.admin):
        raise HTTPException(status_code=403, detail="Only managers or admins can verify another user.")

    cfg = get_config()
    content = await file.read()
    if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio file too large.")

    # NOTE: audio decode, VAD, ECAPA and Whisper are heavy CPU work. Run on a worker thread —
    # calling them directly here blocks the single uvicorn event loop, so a voice upload froze
    # every other request (health checks, polling, other users) for as long as it took. That was
    # tolerable with the small `base` model and is not with large-v3-turbo, where it is 10-15 s.
    try:
        prep = await asyncio.to_thread(
            process_audio_bytes,
            content,
            file.filename or "verify.webm",
            float(cfg["matching"]["min_speech_seconds_for_identify"]),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    min_sec = float(cfg["matching"]["min_speech_seconds_for_identify"])
    if prep.quality.speech_seconds < min_sec or "SILENCE_ONLY" in prep.quality.reason_codes:
        decision = decide_verification(None, prep.quality, device_key=device_key, lang=language or "en")
        return {
            "decision": decision.decision,
            "verified": False,
            "quality_score": prep.quality.score,
            "reason_codes": decision.reason_codes,
            "message": decision.message,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    is_replay = False
    if check_replay:
        rep = await check_and_register_replay(db, prep.raw_audio, user_id=target_uid, sr=prep.sample_rate)
        is_replay = rep.is_replay

    spoof_res = evaluate_spoof_risk(prep.raw_audio, prep.speech_audio, sr=prep.sample_rate, is_replay=is_replay)

    liveness_ok = True
    liveness_detail = None
    if challenge_id:
        lv = await verify_challenge_audio(db, target_uid, challenge_id, prep.clean_audio, sr=prep.sample_rate)
        liveness_ok = lv.passed
        liveness_detail = {
            "passed": lv.passed,
            "expected": lv.expected_phrase,
            "heard": lv.heard_text,
            "word_overlap": lv.word_overlap,
            "reason": lv.reason,
        }

    emb = await asyncio.to_thread(extract_embedding, prep.speech_audio, prep.sample_rate)
    templates = await load_enrolled_templates(db, expected_model_version=emb.model_version)
    target_tpl = [t for t in templates if t.user_id == target_uid]
    scored = score_all_templates(emb.vector, target_tpl)
    scored = apply_asnorm_to_candidates(emb.vector, scored)

    decision = decide_verification(
        claimed_candidate=scored[0] if scored else None,
        quality=prep.quality,
        device_key=device_key,
        liveness_ok=liveness_ok,
        spoof_risk=spoof_res.spoof_risk,
        lang=language or "en",
        probe_consistency=emb.split_consistency,
    )

    if spoof_res.risk_level in ("MEDIUM", "HIGH") and not is_replay:
        db.add(
            SpoofEvent(
                user_id=target_uid,
                spoof_type="synthetic_or_acoustic",
                spoof_score=spoof_res.spoof_risk,
                details=json.dumps({"triggers": spoof_res.triggers, "endpoint": "/verify"}),
            )
        )

    adapted = await maybe_adapt_template(db, target_uid, emb.vector, decision, prep.quality.score)

    await write_audit(
        db,
        "speaker_verify",
        actor_id=current_user.id,
        target_id=target_uid,
        details={
            "decision": decision.decision,
            "final_score": decision.final_score,
            "quality": decision.quality_score,
            "liveness_ok": liveness_ok,
            "spoof_risk": spoof_res.spoof_risk,
            "template_adapted": adapted,
            "reasons": decision.reason_codes,
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    return {
        "decision": decision.decision,
        "verified": decision.identified,
        "user_id": target_uid,
        "confidence_pct": decision.confidence_pct,
        "final_score": decision.final_score,
        "raw_score": decision.raw_score,
        "threshold_used": decision.threshold_used,
        "quality_score": decision.quality_score,
        "liveness_passed": liveness_ok,
        "liveness": liveness_detail,
        "spoof_risk": spoof_res.spoof_risk,
        "spoof_level": spoof_res.risk_level,
        "template_adapted": adapted,
        "reason_codes": decision.reason_codes,
        "message": decision.message,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def _asr_payload(tr) -> dict:
    """How sure Whisper was about the WORDS — distinct from confidence_pct, which is how sure we are
    about WHO spoke. Surfaced on every branch so a shaky transcript gets reviewed rather than having
    its tasks assigned silently."""
    conf = float(getattr(tr, "listen_confidence", 0.0) or 0.0)
    floor = float(get_config().get("asr", {}).get("low_confidence_review_below", 0.55))
    return {
        "model": getattr(tr, "model_used", "") or "",
        "listen_confidence": conf,
        "listen_confidence_pct": round(conf * 100.0, 1),
        "second_listen": bool(getattr(tr, "second_listen", False)),
        "vocabulary_applied": int(getattr(tr, "vocabulary_applied", 0) or 0),
        "needs_review": conf < floor,
    }


@router.post("/voice/process-update")
async def process_voice_update(
    request: Request,
    file: UploadFile = File(...),
    language_hint: Optional[str] = Form("auto"),      # auto | en | hi | gu
    speaker_name: Optional[str] = Form(None),       # optional manual/explicit override
    device_key: Optional[str] = Form(None),
    as_draft: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """
    Record or upload work update voice in English, Hindi, or Gujarati:
    1. Identifies the speaker by voice (unless speaker_name explicitly provided).
    2. If speaker CANNOT be confidently detected -> stops and asks cleanly:
       "Sorry for disturbing, I am not able to detect who is speaking. Please tell me your name first, then speak your work update."
    3. Once speaker is known -> Whisper transcribes & translates Hindi/Gujarati into English ->
       summarizes work -> automatically creates & assigns tasks to that person!
    """
    t0 = time.perf_counter()
    _prune_pending()
    cfg = get_config()
    content = await file.read()
    if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio file too large.")

    hint = None if (not language_hint or language_hint == "auto") else language_hint.lower()

    # NOTE: audio decode, VAD, ECAPA and Whisper are heavy CPU work. Run on a worker thread —
    # calling them directly here blocks the single uvicorn event loop, so a voice upload froze
    # every other request (health checks, polling, other users) for as long as it took. That was
    # tolerable with the small `base` model and is not with large-v3-turbo, where it is 10-15 s.
    try:
        prep = await asyncio.to_thread(
            process_audio_bytes,
            content,
            file.filename or "update.webm",
            float(cfg["matching"]["min_speech_seconds_for_identify"]),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if "SILENCE_ONLY" in prep.quality.reason_codes or prep.quality.speech_seconds < 1.5:
        raise HTTPException(status_code=422, detail="Audio is empty or too short. Please speak clearly for at least 3 seconds.")

    # Transcribe / translate to English locally via Whisper (en / hi / gu).
    # The asr_request_context applies the admin's model choice AND the team/project vocabulary as
    # Whisper hotwords. Without it this endpoint — the one that actually assigns the tasks — heard
    # teammate names phonetically ("Dhrumi" → "Drumi"), so the assignee in a spoken instruction
    # never matched a real user.
    from app.services.meetings.settings_store import asr_request_context
    asr_audio = prep.speech_audio if len(prep.speech_audio) >= 8000 else prep.clean_audio
    _ctx = await asr_request_context(db)

    def _run_asr():
        # asr_context is a ContextVar scope; entering it inside the worker thread keeps the model
        # and vocabulary overrides attached to the transcription that actually runs here.
        with _ctx:
            return transcribe_to_english(asr_audio, sr=prep.sample_rate, language_hint=hint)

    tr = await asyncio.to_thread(_run_asr)

    users_res = await db.execute(select(User).where(User.is_active == True))
    all_users = list(users_res.scalars().all())

    target_user: Optional[User] = None
    resolution_method = "voice_id"
    confidence_pct = 0.0
    decision_label = "ACCEPT"
    reason_codes: List[str] = []

    if speaker_name and speaker_name.strip():
        target_user = match_user_by_spoken_name(speaker_name.strip(), all_users)
        if not target_user:
            raise HTTPException(status_code=404, detail=f"No active team member matched name '{speaker_name}'.")
        resolution_method = "manual"
        confidence_pct = 100.0
    else:
        # 1:N Voice identification (allow >= 1.0s voiced speech so crisp stand-ups match immediately)
        if len(prep.speech_audio) >= int(1.0 * prep.sample_rate):
            emb = await asyncio.to_thread(extract_embedding, prep.speech_audio, prep.sample_rate)
            templates = await load_enrolled_templates(db, expected_model_version=emb.model_version)
            candidates = score_all_templates(emb.vector, templates)
            candidates = apply_asnorm_to_candidates(emb.vector, candidates)
            split_c = emb.split_consistency
        else:
            candidates = []
            split_c = 1.0

        dec = decide_conversational_speaker(
            candidates,
            quality=prep.quality,
            device_key=device_key,
            lang="en",
            probe_consistency=split_c,
        )
        decision_label = dec.decision
        confidence_pct = dec.confidence_pct
        reason_codes = dec.reason_codes

        if dec.identified and dec.matched_user_id:
            target_user = next((u for u in all_users if u.id == dec.matched_user_id), None)
        elif tr.english_text:
            spoken_cand, _ = extract_spoken_name_candidate(tr.english_text)
            if spoken_cand:
                matched_u = match_user_by_spoken_name(spoken_cand, all_users)
                if matched_u:
                    target_user = matched_u
                    resolution_method = "spoken_name"
                    confidence_pct = max(confidence_pct, 80.0)

    # Unknown or uncertain speaker -> emit polite disturbance apology & ask for name
    if target_user is None:
        session_id = str(uuid.uuid4())
        _PENDING_CLARIFICATIONS[session_id] = {
            "english_text": tr.english_text,
            "detected_language": tr.detected_language,
            "expires_at": time.time() + _PENDING_TTL_SECONDS,
        }
        strings = get_strings("en")
        prompt_text = strings.get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN)
        await write_audit(
            db,
            "voice_update_speaker_unknown",
            actor_id=current_user.id,
            details={"decision": decision_label, "reasons": reason_codes},
            ip_address=request.client.host if request.client else None,
        )
        await db.commit()
        return {
            "status": "NEED_SPEAKER_NAME",
            "identified": False,
            "decision": decision_label,
            "session_id": session_id,
            "confidence_pct": confidence_pct,
            "quality_score": prep.quality.score,
            "reason_codes": reason_codes,
            "spoken_prompt": prompt_text,
            "source_language_code": tr.detected_language,
            "source_language": _language_label(tr.detected_language),
            "english_preview": tr.english_text,
            "asr": _asr_payload(tr),
            "available_users": [
                {"id": u.id, "full_name": u.full_name, "username": u.username, "department": u.department}
                for u in all_users
                if u.role != RoleEnum.auditor
            ],
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # Speaker identified -> persist English summary + auto-assign tasks to target_user
    persisted = await _persist_summary_and_tasks(
        db=db,
        target_user=target_user,
        actor_user=current_user,
        english_text=tr.english_text,
        detected_lang=tr.detected_language,
        speaker_confidence=confidence_pct,
        resolution_method=resolution_method,
        as_draft=as_draft,
    )
    await write_audit(
        db,
        "voice_update_summarized_and_assigned",
        actor_id=current_user.id,
        target_id=target_user.id,
        details={
            "resolution_method": resolution_method,
            "source_language": tr.detected_language,
            "tasks_created": len(persisted["assigned_tasks"]),
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    return {
        "status": "PROCESSED",
        "identified": True,
        "decision": decision_label,
        "resolution_method": resolution_method,
        "speaker": {
            "id": target_user.id,
            "username": target_user.username,
            "full_name": target_user.full_name,
            "department": target_user.department,
            "role": target_user.role.value,
        },
        "confidence_pct": confidence_pct,
        "quality_score": prep.quality.score,
        "asr": _asr_payload(tr),
        **persisted,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


@router.post("/voice/clarify-speaker")
async def clarify_speaker_and_process(
    request: Request,
    session_id: Optional[str] = Form(None),
    speaker_name: Optional[str] = Form(None),
    language_hint: Optional[str] = Form("auto"),
    file: Optional[UploadFile] = File(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """
    Follow-up step after 'Sorry for disturbing, I am not able to detect who is speaking.
    Please tell me your name first, then speak your work update.'
    Accepts spoken audio (e.g. 'My name is Rahul and today I finished...') and/or typed speaker_name,
    matches the employee, produces the English summary, and auto-assigns all tasks to that person.
    """
    t0 = time.perf_counter()
    _prune_pending()
    cfg = get_config()
    hint = None if (not language_hint or language_hint == "auto") else language_hint.lower()

    buffered = _PENDING_CLARIFICATIONS.get(session_id) if session_id else None
    english_text = ""
    detected_lang = "en"
    spoken_candidate = None
    remainder_text = ""
    quality_score = 100.0

    if file is not None:
        content = await file.read()
        if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Audio file too large.")
        if content:
            prep = await asyncio.to_thread(
                process_audio_bytes, content, file.filename or "clarify.webm", 0.8
            )
            quality_score = prep.quality.score
            asr_audio = prep.clean_audio if len(prep.clean_audio) >= 4800 else prep.raw_audio
            # Same vocabulary boost here: this clip is usually someone saying their own NAME, which
            # is precisely what the hotwords exist to get right.
            from app.services.meetings.settings_store import asr_request_context
            _cctx = await asr_request_context(db)

            def _run_clarify_asr():
                with _cctx:
                    return transcribe_to_english(asr_audio, sr=prep.sample_rate, language_hint=hint)

            tr = await asyncio.to_thread(_run_clarify_asr)
            detected_lang = tr.detected_language
            spoken_candidate, remainder_text = extract_spoken_name_candidate(tr.english_text)
            english_text = remainder_text.strip() if len(remainder_text.strip()) >= 12 else ""

    users_res = await db.execute(select(User).where(User.is_active == True))
    all_users = list(users_res.scalars().all())

    lookup_name = (speaker_name or spoken_candidate or "").strip()
    target_user = match_user_by_spoken_name(lookup_name, all_users) if lookup_name else None

    if target_user is None:
        return {
            "status": "SPEAKER_NAME_NOT_MATCHED",
            "identified": False,
            "extracted_name": lookup_name or None,
            "spoken_prompt": (
                f"I heard '{lookup_name}', which did not match a team profile. Please say or select your exact team name."
                if lookup_name
                else "I could not hear your name clearly. Please tell me or select your name to continue."
            ),
            "available_users": [
                {"id": u.id, "full_name": u.full_name, "username": u.username, "department": u.department}
                for u in all_users
                if u.role != RoleEnum.auditor
            ],
        }

    # Use newly spoken update text, or fall back to buffered previous speech from session_id
    if not english_text and buffered and buffered.get("english_text"):
        english_text = buffered["english_text"]
        if detected_lang == "en" and buffered.get("detected_language"):
            detected_lang = buffered["detected_language"]

    if session_id:
        _PENDING_CLARIFICATIONS.pop(session_id, None)

    if not english_text:
        return {
            "status": "NEED_UPDATE_AUDIO",
            "identified": True,
            "speaker": {"id": target_user.id, "full_name": target_user.full_name, "username": target_user.username},
            "spoken_prompt": f"Thank you {target_user.full_name}. Please speak your daily work update now.",
        }

    resolution_method = "spoken_name" if (not speaker_name and spoken_candidate) else "manual"
    persisted = await _persist_summary_and_tasks(
        db=db,
        target_user=target_user,
        actor_user=current_user,
        english_text=english_text,
        detected_lang=detected_lang,
        speaker_confidence=100.0 if speaker_name else 85.0,
        resolution_method=resolution_method,
    )
    await write_audit(
        db,
        "voice_update_clarified_and_assigned",
        actor_id=current_user.id,
        target_id=target_user.id,
        details={
            "resolution_method": resolution_method,
            "source_language": detected_lang,
            "tasks_created": len(persisted["assigned_tasks"]),
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    return {
        "status": "PROCESSED",
        "identified": True,
        "decision": "ACCEPT",
        "resolution_method": resolution_method,
        "speaker": {
            "id": target_user.id,
            "username": target_user.username,
            "full_name": target_user.full_name,
            "department": target_user.department,
            "role": target_user.role.value,
        },
        "quality_score": quality_score,
        **persisted,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


class ApproveReportBody(BaseModel):
    english_summary: Optional[str] = None
    completed_work: Optional[List[str]] = None
    pending_work: Optional[List[str]] = None
    tomorrow_plan: Optional[List[str]] = None
    blockers: Optional[List[str]] = None
    follow_up_answer: Optional[str] = None


@router.post("/voice/approve-report/{summary_id}")
async def approve_employee_report(
    summary_id: str,
    body: ApproveReportBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """Module 2 safeguard: Employee reviews, corrects, answers follow-ups, and approves their AI report."""
    row = (await db.execute(select(MeetingSummary).where(MeetingSummary.id == summary_id))).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "Summary report not found")
    if row.user_id != current_user.id and current_user.role not in (RoleEnum.manager, RoleEnum.admin, RoleEnum.sub_manager):
        raise HTTPException(403, "You can only approve your own stand-up report.")

    if body.follow_up_answer is not None:
        row.follow_up_answer = body.follow_up_answer.strip()
    if current_user.role in (RoleEnum.manager, RoleEnum.admin):
        if body.english_summary is not None:
            row.summary = body.english_summary.strip()
        if body.completed_work is not None:
            row.completed_work = json.dumps(body.completed_work)
        if body.pending_work is not None:
            row.pending_work = json.dumps(body.pending_work)
        if body.tomorrow_plan is not None:
            row.tomorrow_plan = json.dumps(body.tomorrow_plan)
        if body.blockers is not None:
            row.blockers = json.dumps(body.blockers)
    row.approved_by_employee = True

    await write_audit(
        db,
        "employee_report_approved",
        actor_id=current_user.id,
        target_id=row.id,
        details={"follow_up_answered": bool(body.follow_up_answer)},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {
        "id": row.id,
        "approved_by_employee": True,
        "english_summary": row.summary,
        "follow_up_answer": row.follow_up_answer,
    }
