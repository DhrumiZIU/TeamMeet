"""
app/api/attendance.py
Voice & fallback (PIN / TOTP / Manager Override) attendance check-in/checkout,
duplicate-punch prevention, shift grace rules, and CSV export.
"""
import csv
import io
import json
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.audio.preprocess import process_audio_bytes
from app.core.embedding.embedder import extract_embedding
from app.core.embedding.template_manager import load_enrolled_templates
from app.core.matching.asnorm import apply_asnorm_to_candidates
from app.core.matching.decision import decide_verification
from app.core.matching.scoring import score_all_templates
from app.core.security.antispoof import evaluate_spoof_risk
from app.core.security.audit import write_audit
from app.core.security.auth import (
    ensure_utc,
    require_enrolled,
    require_manager,
    require_supervisor,
    utcnow,
    verify_password,
    verify_totp,
    visible_users_for_actor,
)
from app.core.security.crypto import decrypt_str
from app.core.security.liveness import verify_challenge_audio
from app.core.security.replay import check_and_register_replay
from app.db.models import (
    Attendance,
    AttendanceTypeEnum,
    DecisionEnum,
    MethodEnum,
    RoleEnum,
    SpoofEvent,
    User,
)
from app.db.session import get_db

router = APIRouter(prefix="/attendance", tags=["attendance"])


class OverrideRequest(BaseModel):
    user_id: str
    type: AttendanceTypeEnum
    override_reason: str


async def _check_duplicate_punch(db: AsyncSession, user_id: str, punch_type: AttendanceTypeEnum):
    mins = int(get_config()["attendance"].get("duplicate_punch_minutes", 5))
    cutoff = utcnow() - timedelta(minutes=mins)
    rows = (
        await db.execute(
            select(Attendance)
            .where(Attendance.user_id == user_id, Attendance.type == punch_type)
            .order_by(Attendance.timestamp.desc())
            .limit(1)
        )
    ).scalars().all()
    if rows and ensure_utc(rows[0].timestamp) >= cutoff:
        raise HTTPException(
            status_code=409,
            detail=f"Duplicate {punch_type.value} prevented (wait {mins} minutes between identical punches).",
        )


async def _handle_punch(
    punch_type: AttendanceTypeEnum,
    request: Request,
    db: AsyncSession,
    current_user: User,
    file: Optional[UploadFile],
    challenge_id: Optional[str],
    pin: Optional[str],
    totp_code: Optional[str],
    device_id: Optional[str],
):
    await _check_duplicate_punch(db, current_user.id, punch_type)
    ip = request.client.host if request.client else None

    # Non-voice fallback: PIN or TOTP
    if file is None:
        if pin and current_user.pin_hash and verify_password(pin, current_user.pin_hash):
            rec = Attendance(
                user_id=current_user.id,
                type=punch_type,
                timestamp=utcnow(),
                method=MethodEnum.pin,
                device_id=device_id,
                liveness_passed=True,
                decision=DecisionEnum.accept,
            )
            db.add(rec)
            await write_audit(db, f"attendance_{punch_type.value}_pin", actor_id=current_user.id, ip_address=ip)
            await db.commit()
            return {"status": "RECORDED", "method": "pin", "type": punch_type.value, "decision": "ACCEPT"}

        if totp_code and current_user.totp_enabled and current_user.totp_secret:
            secret = decrypt_str(current_user.totp_secret)
            if verify_totp(secret, totp_code):
                rec = Attendance(
                    user_id=current_user.id,
                    type=punch_type,
                    timestamp=utcnow(),
                    method=MethodEnum.totp,
                    device_id=device_id,
                    liveness_passed=True,
                    decision=DecisionEnum.accept,
                )
                db.add(rec)
                await write_audit(db, f"attendance_{punch_type.value}_totp", actor_id=current_user.id, ip_address=ip)
                await db.commit()
                return {"status": "RECORDED", "method": "totp", "type": punch_type.value, "decision": "ACCEPT"}

        raise HTTPException(400, "Provide voice audio (with optional challenge) OR valid PIN/TOTP.")

    # Voice verification + optional liveness + replay + anti-spoof
    cfg = get_config()
    content = await file.read()
    if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
        raise HTTPException(413, "Audio file too large.")

    try:
        prep = process_audio_bytes(
            content,
            filename=file.filename or "attendance.webm",
            min_speech_seconds=float(cfg["matching"]["min_speech_seconds_for_identify"]),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))

    rep = await check_and_register_replay(db, prep.raw_audio, user_id=current_user.id, sr=prep.sample_rate)
    spoof = evaluate_spoof_risk(prep.raw_audio, prep.speech_audio, sr=prep.sample_rate, is_replay=rep.is_replay)

    liveness_ok = True
    if challenge_id:
        lv = await verify_challenge_audio(db, current_user.id, challenge_id, prep.clean_audio, sr=prep.sample_rate)
        liveness_ok = lv.passed

    emb = extract_embedding(prep.speech_audio, sr=prep.sample_rate) if len(prep.speech_audio) >= 16000 else None
    candidates = []
    if emb is not None:
        templates = [t for t in await load_enrolled_templates(db, expected_model_version=emb.model_version) if t.user_id == current_user.id]
        candidates = apply_asnorm_to_candidates(emb.vector, score_all_templates(emb.vector, templates))

    dec = decide_verification(
        claimed_candidate=candidates[0] if candidates else None,
        quality=prep.quality,
        device_key=device_id,
        liveness_ok=liveness_ok,
        spoof_risk=spoof.spoof_risk,
    )

    if spoof.risk_level in ("MEDIUM", "HIGH") and not rep.is_replay:
        db.add(
            SpoofEvent(
                user_id=current_user.id,
                spoof_type="synthetic_or_acoustic",
                spoof_score=spoof.spoof_risk,
                details=json.dumps({"triggers": spoof.triggers, "endpoint": f"/attendance/{punch_type.value}"}),
            )
        )

    rec = Attendance(
        user_id=current_user.id,
        type=punch_type,
        timestamp=utcnow(),
        score=dec.final_score,
        method=MethodEnum.voice,
        device_id=device_id,
        liveness_passed=liveness_ok,
        decision=DecisionEnum(dec.decision),
    )
    if dec.decision == "ACCEPT":
        db.add(rec)

    await write_audit(
        db,
        f"attendance_{punch_type.value}_voice",
        actor_id=current_user.id,
        details={
            "decision": dec.decision,
            "score": dec.final_score,
            "liveness": liveness_ok,
            "spoof_risk": spoof.spoof_risk,
            "reasons": dec.reason_codes,
        },
        ip_address=ip,
    )
    await db.commit()

    return {
        "status": "RECORDED" if dec.decision == "ACCEPT" else dec.decision,
        "decision": dec.decision,
        "type": punch_type.value,
        "score": dec.final_score,
        "confidence_pct": dec.confidence_pct,
        "liveness_passed": liveness_ok,
        "spoof_risk": spoof.spoof_risk,
        "reason_codes": dec.reason_codes,
        "message": dec.message,
    }


@router.post("/checkin")
async def checkin(
    request: Request,
    file: Optional[UploadFile] = File(None),
    challenge_id: Optional[str] = Form(None),
    pin: Optional[str] = Form(None),
    totp_code: Optional[str] = Form(None),
    device_id: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    return await _handle_punch(AttendanceTypeEnum.checkin, request, db, current_user, file, challenge_id, pin, totp_code, device_id)


@router.post("/checkout")
async def checkout(
    request: Request,
    file: Optional[UploadFile] = File(None),
    challenge_id: Optional[str] = Form(None),
    pin: Optional[str] = Form(None),
    totp_code: Optional[str] = Form(None),
    device_id: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    return await _handle_punch(AttendanceTypeEnum.checkout, request, db, current_user, file, challenge_id, pin, totp_code, device_id)


@router.post("/override")
async def manager_override_attendance(
    body: OverrideRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    manager: User = Depends(require_supervisor),
):
    """Supervisor override with mandatory reason (department-scoped for sub_manager)."""
    if len(body.override_reason.strip()) < 5:
        raise HTTPException(422, "Mandatory override_reason must be at least 5 characters.")
    u = (await db.execute(select(User).where(User.id == body.user_id))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "Employee not found")
    if manager.role == RoleEnum.sub_manager and (u.department or "").lower() != (manager.department or "").lower():
        raise HTTPException(403, "Sub-manager can only override attendance within their department.")

    rec = Attendance(
        user_id=u.id,
        type=body.type,
        timestamp=utcnow(),
        method=MethodEnum.manual,
        liveness_passed=True,
        decision=DecisionEnum.accept,
        override_by=manager.id,
        override_reason=body.override_reason.strip(),
    )
    db.add(rec)
    await write_audit(
        db,
        "attendance_manager_override",
        actor_id=manager.id,
        target_id=u.id,
        details={"type": body.type.value, "reason": body.override_reason.strip()},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"status": "RECORDED", "employee": u.full_name, "type": body.type.value, "override_by": manager.full_name}


@router.get("")
async def list_attendance(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """Managers/Admins/Auditors see team attendance & missing check-ins; Employees see own logs."""
    cfg = get_config()["attendance"]
    shift_h = int(cfg.get("shift_start_hour_utc", 4))
    shift_m = int(cfg.get("shift_start_minute_utc", 0))
    grace_m = int(cfg.get("grace_period_minutes", 15))

    is_privileged = current_user.role in (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor)
    all_active = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    users = visible_users_for_actor(current_user, all_active) if is_privileged else [current_user]
    users_by_id = {u.id: u for u in users}
    allowed_ids = set(users_by_id.keys())

    q = select(Attendance).order_by(Attendance.timestamp.desc()).limit(250)
    if not is_privileged:
        q = select(Attendance).where(Attendance.user_id == current_user.id).order_by(Attendance.timestamp.desc()).limit(100)

    rows = [r for r in (await db.execute(q)).scalars().all() if r.user_id in allowed_ids]
    today = utcnow().date()
    checked_in_today = set()
    records_out = []

    for r in rows:
        ts = ensure_utc(r.timestamp)
        if r.type == AttendanceTypeEnum.checkin and ts.date() == today and r.decision == DecisionEnum.accept:
            checked_in_today.add(r.user_id)
        shift_cutoff = ts.replace(hour=shift_h, minute=shift_m, second=0, microsecond=0) + timedelta(minutes=grace_m)
        late = bool(r.type == AttendanceTypeEnum.checkin and ts > shift_cutoff)
        u = users_by_id.get(r.user_id)
        ov = users_by_id.get(r.override_by) if r.override_by else None
        records_out.append({
            "id": r.id,
            "user_id": r.user_id,
            "employee_name": u.full_name if u else "Unknown",
            "department": u.department if u else "",
            "type": r.type.value,
            "timestamp": ts.isoformat(),
            "score": round(r.score, 4) if r.score is not None else None,
            "method": r.method.value if r.method else "voice",
            "liveness_passed": r.liveness_passed,
            "decision": r.decision.value if r.decision else None,
            "late": late,
            "override_by_name": ov.full_name if ov else None,
            "override_reason": r.override_reason,
        })

    missed_today = []
    if is_privileged:
        missed_today = [
            {"id": u.id, "full_name": u.full_name, "department": u.department or "General"}
            for u in users
            if u.role in (RoleEnum.employee, RoleEnum.sub_manager, RoleEnum.manager)
            and not getattr(u, "on_leave", False)
            and u.id not in checked_in_today
        ]

    return {"records": records_out, "checked_in_today_count": len(checked_in_today), "missed_today": missed_today}


@router.get("/export-csv")
async def export_attendance_csv(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    all_users = list((await db.execute(select(User))).scalars().all())
    scoped = visible_users_for_actor(actor, all_users)
    users = {u.id: u for u in scoped}
    rows = [
        r for r in (await db.execute(select(Attendance).order_by(Attendance.timestamp.desc()))).scalars().all()
        if r.user_id in users
    ]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Employee", "Department", "Type", "Timestamp (UTC)", "Method", "Decision", "Score", "Liveness", "Override Reason"])
    for r in rows:
        u = users.get(r.user_id)
        w.writerow([
            u.full_name if u else r.user_id,
            u.department if u else "",
            r.type.value,
            ensure_utc(r.timestamp).isoformat(),
            r.method.value if r.method else "",
            r.decision.value if r.decision else "",
            r.score or "",
            r.liveness_passed,
            r.override_reason or "",
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="Attendance_{utcnow().date().isoformat()}.csv"'},
    )
