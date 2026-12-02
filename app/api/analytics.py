"""
app/api/analytics.py
Manager/Admin/Auditor Analytics Dashboard API + Ask-AI (text & voice) +
Misidentification Feedback Log + AI Smart-Assign Task Recommendations.
"""
import json
from collections import Counter, defaultdict
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.audio.preprocess import process_audio_bytes
from app.core.embedding.model_loader import get_model_health
from app.core.security.audit import write_audit
from app.core.security.auth import (
    ensure_utc,
    require_auditor,
    require_enrolled,
    require_manager,
    require_supervisor,
    utcnow,
    visible_users_for_actor,
)
from app.db.models import (
    AuditLog,
    DeviceProfile,
    Embedding,
    MeetingSummary,
    MisidentificationLog,
    RoleEnum,
    SpoofEvent,
    Task,
    User,
)
from app.db.session import get_db
from app.services.ask_ai import answer_ask_ai
from app.services.drift import get_user_drift_health
from app.services.whisper_service import transcribe_to_english

router = APIRouter(prefix="/analytics", tags=["analytics"])


class AskAIRequest(BaseModel):
    question: str


class MisidBody(BaseModel):
    true_user_id: Optional[str] = None
    predicted_id: Optional[str] = None
    score: Optional[float] = None
    admin_feedback: str


async def _require_analytics_viewer(current_user: User = Depends(require_enrolled)) -> User:
    if current_user.role not in (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor):
        raise HTTPException(403, "Supervisor, Manager, Admin, or Auditor role required for team analytics.")
    return current_user


@router.get("/overview")
async def analytics_overview(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(_require_analytics_viewer),
):
    """Comprehensive analytics payload for Manager/Sub-Manager/Admin/Auditor offline Chart.js UI."""
    all_users = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    users = visible_users_for_actor(actor, all_users)
    users_by_id = {u.id: u for u in users}
    non_auditors = [u for u in users if u.role != RoleEnum.auditor]
    enrolled_cnt = sum(1 for u in non_auditors if u.voice_registered)
    enroll_pct = round((enrolled_cnt / len(non_auditors)) * 100.0, 1) if non_auditors else 0.0

    # Parse identification & verification audit events
    logs = list(
        (await db.execute(
            select(AuditLog)
            .where(AuditLog.action.in_(["speaker_identify", "speaker_verify", "voice_update_speaker_unknown"]))
            .order_by(AuditLog.id.desc())
            .limit(400)
        )).scalars().all()
    )

    decision_counts = Counter({"ACCEPT": 0, "STEP_UP": 0, "REJECT": 0, "UNKNOWN_SPEAKER": 0})
    reason_counts = Counter()
    daily_trend = defaultdict(lambda: {"accept": 0, "step_up": 0, "reject": 0, "unknown": 0})
    hist_accept = [0] * 10
    hist_non_accept = [0] * 10
    qualities = []

    for row in logs:
        day_str = ensure_utc(row.timestamp).date().isoformat()
        try:
            det = json.loads(row.details or "{}")
        except Exception:
            det = {}
        dec = det.get("decision") or ("UNKNOWN_SPEAKER" if row.action == "voice_update_speaker_unknown" else "REJECT")
        decision_counts[dec] += 1
        daily_trend[day_str][dec.lower() if dec != "UNKNOWN_SPEAKER" else "unknown"] += 1

        for r in det.get("reasons", []):
            reason_counts[r] += 1

        q_val = det.get("quality")
        if isinstance(q_val, (int, float)):
            qualities.append(float(q_val))

        score = det.get("final_score")
        if isinstance(score, (int, float)):
            bucket = max(0, min(9, int(float(score) * 10)))
            if dec == "ACCEPT":
                hist_accept[bucket] += 1
            else:
                hist_non_accept[bucket] += 1

    # Re-enrollment drift flags per user
    re_enroll_needed = []
    for u in non_auditors:
        dh = await get_user_drift_health(db, u)
        if dh["needs_re_enrollment"] or not u.voice_registered:
            re_enroll_needed.append({
                "user_id": u.id,
                "full_name": u.full_name,
                "reason": "Not enrolled yet" if not u.voice_registered else (
                    "Model mismatch" if dh["model_mismatch"] else (
                        "6-month renewal due" if dh["overdue_re_enrollment"] else "Rising reject rate"
                    )
                ),
            })

    # Spoof alerts
    spoofs = list((await db.execute(select(SpoofEvent).order_by(SpoofEvent.created_at.desc()).limit(25))).scalars().all())
    # Device profiles
    devices = list((await db.execute(select(DeviceProfile))).scalars().all())
    # Sample quality from embeddings
    embs = list((await db.execute(select(Embedding).where(Embedding.is_centroid == False))).scalars().all())
    avg_enroll_q = round(sum(e.quality_score for e in embs if e.quality_score is not None) / max(1, sum(1 for e in embs if e.quality_score is not None)), 1) if embs else 0.0

    # Estimated FAR/FRR trend proxies from misidentification logs + daily rejections
    misids = list((await db.execute(select(MisidentificationLog).order_by(MisidentificationLog.created_at.desc()).limit(50))).scalars().all())
    trend_days = sorted(daily_trend.keys())[-7:]
    trend_out = []
    for d in trend_days:
        c = daily_trend[d]
        tot = max(1, sum(c.values()))
        est_frr = round((c["reject"] + c["step_up"]) / tot, 3)
        trend_out.append({"date": d, **c, "est_frr": est_frr})

    return {
        "enrollment": {
            "total_users": len(non_auditors),
            "enrolled_users": enrolled_cnt,
            "completion_pct": enroll_pct,
            "avg_enrollment_quality": avg_enroll_q,
            "users_needing_re_enrollment": re_enroll_needed,
        },
        "identifications": {
            "total": len(logs),
            "counts": dict(decision_counts),
            "reject_reasons": dict(reason_counts.most_common(10)),
        },
        "score_histogram": {
            "bins": [f"{i/10:.1f}-{(i+1)/10:.1f}" for i in range(10)],
            "accept": hist_accept,
            "other": hist_non_accept,
        },
        "far_frr_trend": trend_out,
        "misidentifications_count": len(misids),
        "devices": [
            {"fingerprint": d.fingerprint, "mic_label": d.mic_label or d.fingerprint, "sample_rate": d.sample_rate, "threshold": d.similarity_threshold}
            for d in devices
        ],
        "avg_probe_quality": round(sum(qualities) / len(qualities), 1) if qualities else avg_enroll_q,
        "spoof_alerts": [
            {
                "id": s.id,
                "user_id": s.user_id,
                "user_name": users_by_id[s.user_id].full_name if s.user_id in users_by_id else "Unknown",
                "spoof_type": s.spoof_type,
                "spoof_score": s.spoof_score,
                "details": s.details,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in spoofs
        ],
        "system_health": get_model_health(),
    }


@router.post("/misidentification")
async def log_misidentification(
    body: MisidBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    entry = MisidentificationLog(
        submitted_by=actor.id,
        true_user_id=body.true_user_id,
        predicted_id=body.predicted_id,
        score=body.score,
        admin_feedback=body.admin_feedback,
    )
    db.add(entry)
    await write_audit(
        db,
        "misidentification_reported",
        actor_id=actor.id,
        target_id=body.true_user_id,
        details={"predicted_id": body.predicted_id, "score": body.score, "feedback": body.admin_feedback},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {"id": entry.id, "status": "LOGGED"}


@router.get("/misidentifications")
async def list_misidentifications(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(_require_analytics_viewer),
):
    """List logged speaker misidentification feedback entries."""
    all_users = list((await db.execute(select(User))).scalars().all())
    users_by_id = {u.id: u for u in all_users}
    rows = list((await db.execute(select(MisidentificationLog).order_by(MisidentificationLog.created_at.desc()).limit(100))).scalars().all())
    if actor.role == RoleEnum.sub_manager:
        dept = (actor.department or "").lower()
        rows = [
            r for r in rows
            if r.submitted_by == actor.id
            or (r.true_user_id in users_by_id and (users_by_id[r.true_user_id].department or "").lower() == dept)
        ]
    return {
        "items": [
            {
                "id": r.id,
                "submitted_by": r.submitted_by,
                "submitted_by_name": users_by_id[r.submitted_by].full_name if r.submitted_by in users_by_id else "System",
                "true_user_id": r.true_user_id,
                "true_user_name": users_by_id[r.true_user_id].full_name if r.true_user_id in users_by_id else "Unknown",
                "predicted_id": r.predicted_id,
                "predicted_name": users_by_id[r.predicted_id].full_name if r.predicted_id in users_by_id else (r.predicted_id or "Unknown"),
                "score": r.score,
                "admin_feedback": r.admin_feedback,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }


@router.delete("/misidentification/{entry_id}")
async def delete_misidentification(
    entry_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    """Delete a misidentification feedback entry (Manager or Admin)."""
    row = (await db.execute(select(MisidentificationLog).where(MisidentificationLog.id == entry_id))).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "Feedback entry not found")
    await write_audit(
        db,
        "misidentification_feedback_deleted",
        actor_id=actor.id,
        target_id=entry_id,
        details={"true_user_id": row.true_user_id},
        ip_address=request.client.host if request.client else None,
    )
    await db.delete(row)
    await db.commit()
    return {"id": entry_id, "detail": "Misidentification feedback deleted."}


@router.get("/smart-assign")
async def smart_assign_recommendations(
    department_hint: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """AI Smart-Assign: rank available members by open workload, completion speed, leave status & department fit."""
    all_u = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    scoped = visible_users_for_actor(actor, all_u)
    users = [
        u for u in scoped
        if u.role in (RoleEnum.employee, RoleEnum.sub_manager, RoleEnum.manager) and not getattr(u, "on_leave", False)
    ]
    tasks = list((await db.execute(select(Task))).scalars().all())

    ranked = []
    for u in users:
        ut = [t for t in tasks if t.assignee_id == u.id]
        open_cnt = sum(1 for t in ut if t.status != "Completed")
        done_cnt = sum(1 for t in ut if t.status == "Completed")
        comp_rate = (done_cnt / len(ut)) if ut else 0.75
        dept_bonus = 20.0 if (department_hint and u.department and department_hint.lower() in u.department.lower()) else 0.0
        fit_score = round(max(0.0, 100.0 - open_cnt * 12.0 + comp_rate * 20.0 + dept_bonus), 1)
        ranked.append({
            "user_id": u.id,
            "full_name": u.full_name,
            "department": u.department or "General",
            "open_tasks": open_cnt,
            "completed_tasks": done_cnt,
            "fit_score": min(99.9, fit_score),
            "reason": f"{open_cnt} open task(s), {round(comp_rate * 100)}% completion rate" + (" · Dept match" if dept_bonus else ""),
        })
    ranked.sort(key=lambda x: x["fit_score"], reverse=True)
    return {"recommendations": ranked}


@router.post("/ask-ai")
async def ask_ai_text(
    body: AskAIRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """Natural-language operational query (strictly scoped by user role)."""
    res = await answer_ask_ai(db, body.question, current_user)
    return {"question": body.question, **res}


@router.post("/ask-ai-voice")
async def ask_ai_voice(
    file: UploadFile = File(...),
    language_hint: Optional[str] = Form("auto"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """Voice Ask-AI ('What is blocked today?'): translates EN/HI/GU question via Whisper and answers from local DB."""
    cfg = get_config()
    content = await file.read()
    if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
        raise HTTPException(413, "Audio file too large.")
    hint = None if (not language_hint or language_hint == "auto") else language_hint.lower()
    prep = process_audio_bytes(content, filename=file.filename or "ask.webm", min_speech_seconds=0.5)
    asr_audio = prep.clean_audio if len(prep.clean_audio) >= 4800 else prep.raw_audio
    tr = transcribe_to_english(asr_audio, sr=prep.sample_rate, language_hint=hint)
    res = await answer_ask_ai(db, tr.english_text, current_user)
    return {
        "transcribed_question": tr.english_text,
        "source_language": tr.detected_language,
        **res,
    }


def _build_heatmap(dates_list) -> list[dict]:
    from datetime import timedelta
    today = utcnow().date()
    counts = Counter(dates_list)
    cells = []
    for offset in range(27, -1, -1):
        d = today - timedelta(days=offset)
        cells.append({"date": d.isoformat(), "weekday": d.strftime("%a"), "count": counts.get(d, 0)})
    return cells


@router.get("/personal-insights")
async def personal_insights(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_enrolled),
):
    """Module 1 Employee insights: peak weekday, opt-in streak, activity heatmap, stand-up status & carry-forward count."""
    tasks = list((await db.execute(select(Task).where(Task.assignee_id == current_user.id))).scalars().all())
    summaries = list(
        (await db.execute(
            select(MeetingSummary)
            .where(MeetingSummary.user_id == current_user.id)
            .order_by(MeetingSummary.meeting_date.desc())
        )).scalars().all()
    )
    today = utcnow().date()
    done_tasks = [t for t in tasks if t.status == "Completed"]
    day_counts = Counter(ensure_utc(t.updated_at or t.created_at).strftime("%A") for t in done_tasks if (t.updated_at or t.created_at))
    peak_day = day_counts.most_common(1)[0][0] if day_counts else None

    submitted_today = any(ensure_utc(s.meeting_date).date() == today for s in summaries if s.meeting_date)
    if getattr(current_user, "on_leave", False):
        meeting_status = "On Leave"
    elif submitted_today:
        meeting_status = "Attended"
    else:
        meeting_status = "Upcoming (7:00 PM)"

    activity_dates = [ensure_utc(s.meeting_date).date() for s in summaries if s.meeting_date] + [
        ensure_utc(t.updated_at or t.created_at).date() for t in done_tasks if (t.updated_at or t.created_at)
    ]
    insight_msg = (
        f"You finish most tasks on {peak_day}s."
        if peak_day
        else "Complete tasks and daily 7 PM updates to unlock your personal productivity peak day."
    )

    return {
        "employee_id": current_user.id,
        "full_name": current_user.full_name,
        "department": current_user.department or "General",
        "meeting_status": meeting_status,
        "insight_headline": insight_msg,
        "peak_weekday": peak_day,
        "completion_rate_pct": round((len(done_tasks) / len(tasks)) * 100.0, 1) if tasks else 0.0,
        "carry_forward_total": sum(int(getattr(t, "carry_forward_count", 0) or 0) for t in tasks),
        "streak_count": int(getattr(current_user, "streak_count", 0) or 0) if getattr(current_user, "streak_opt_in", True) else 0,
        "longest_streak": int(getattr(current_user, "longest_streak", 0) or 0) if getattr(current_user, "streak_opt_in", True) else 0,
        "current_mood": getattr(current_user, "current_mood", None),
        "heatmap": _build_heatmap(activity_dates),
    }


@router.get("/fair-scores")
async def fair_performance_scores(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_enrolled),
):
    """
    Explainable Fair Performance Scoring + Project Health (Red/Amber/Green) +
    Delay Risk & Leave What-If Capacity Planner.
    """
    all_users = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    if actor.role in (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor):
        members = [u for u in visible_users_for_actor(actor, all_users) if u.role != RoleEnum.auditor]
    else:
        members = [actor]

    tasks = list((await db.execute(select(Task))).scalars().all())
    summaries = list((await db.execute(select(MeetingSummary).order_by(MeetingSummary.meeting_date.desc()))).scalars().all())
    today = utcnow().date()

    member_scores = []
    leave_reassignments = []
    all_activity_dates = []

    for u in members:
        ut = [t for t in tasks if t.assignee_id == u.id]
        us = [s for s in summaries if s.user_id == u.id]
        done = [t for t in ut if t.status == "Completed"]
        overdue = [t for t in ut if t.status != "Completed" and t.deadline and ensure_utc(t.deadline).date() < today]
        high_comp = sum(1 for t in done if getattr(t, "complexity", "Medium") == "High")
        external_blockers = sum(len(json.loads(s.blockers or "[]")) for s in us)

        delivery = round((len(done) / len(ut)) * 100.0, 1) if ut else 80.0
        # Fair scoring: exclude penalty when external blockers exist!
        penalty = max(0.0, (len(overdue) * 8.0) - (external_blockers * 4.0))
        delivery = max(35.0, min(100.0, delivery - penalty))
        complexity_score = min(100.0, 65.0 + high_comp * 10.0)
        rated = [s.manager_rating for s in us if getattr(s, "manager_rating", None)]
        quality_score = round((sum(rated) / len(rated)) * 20.0, 1) if rated else 82.0
        reliability = min(100.0, 60.0 + len(us) * 8.0 + int(getattr(u, "streak_count", 0) or 0) * 4.0)
        collaboration = 85.0 if external_blockers or any(t.accepted for t in ut) else 75.0
        overall = round(0.30 * delivery + 0.20 * complexity_score + 0.20 * quality_score + 0.20 * reliability + 0.10 * collaboration, 1)

        all_activity_dates.extend(ensure_utc(s.meeting_date).date() for s in us if s.meeting_date)
        member_scores.append({
            "user_id": u.id,
            "full_name": u.full_name,
            "department": u.department or "General",
            "role": u.role.value,
            "on_leave": bool(getattr(u, "on_leave", False)),
            "streak": int(getattr(u, "streak_count", 0) or 0) if getattr(u, "streak_opt_in", True) else 0,
            "overall_score": overall,
            "breakdown": {
                "delivery": delivery,
                "complexity": complexity_score,
                "quality": quality_score,
                "reliability": reliability,
                "collaboration": collaboration,
                "external_blockers_excluded": external_blockers,
            },
            "explain": f"Delivery {delivery}% (external blockers excluded from penalties), {len(done)}/{len(ut)} tasks complete, {len(us)} stand-up update(s).",
            "delay_risk_tasks": len(overdue) + sum(1 for t in ut if getattr(t, "carry_forward_count", 0) >= 2),
        })

        # What-If Leave Reassignment suggestions
        if getattr(u, "on_leave", False):
            urgent_open = [t for t in ut if t.status != "Completed" and t.priority == "High"]
            active_peers = [p for p in members if p.id != u.id and not getattr(p, "on_leave", False)]
            if urgent_open and active_peers:
                candidate = min(active_peers, key=lambda p: sum(1 for tk in tasks if tk.assignee_id == p.id and tk.status != "Completed"))
                for tk in urgent_open[:3]:
                    leave_reassignments.append({
                        "task_id": tk.id,
                        "task_title": tk.title,
                        "absent_employee": u.full_name,
                        "suggested_assignee_id": candidate.id,
                        "suggested_assignee_name": candidate.full_name,
                        "reason": f"{u.full_name} is on leave; {candidate.full_name} has lowest open workload.",
                    })

    # Project Health (Red / Amber / Green)
    proj_map: dict[str, list[Task]] = defaultdict(list)
    allowed_uid = {u.id for u in members}
    for t in tasks:
        if t.assignee_id in allowed_uid:
            proj_map[t.project or "General"].append(t)

    project_health = []
    for pname, pt in proj_map.items():
        overdue_cnt = sum(1 for t in pt if t.status != "Completed" and t.deadline and ensure_utc(t.deadline).date() < today)
        done_cnt = sum(1 for t in pt if t.status == "Completed")
        health = "Red" if overdue_cnt >= 2 else ("Amber" if overdue_cnt == 1 else "Green")
        project_health.append({
            "project": pname,
            "health": health,
            "total_tasks": len(pt),
            "completed": done_cnt,
            "overdue": overdue_cnt,
        })

    return {
        "scores": member_scores,
        "project_health": project_health,
        "leave_reassignments": leave_reassignments,
        "heatmap": _build_heatmap(all_activity_dates),
    }


@router.get("/meeting-digest")
async def sixty_second_meeting_digest(
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """Module 3: Concise ~60-second audio-ready executive digest for Managers & Sub-Managers."""
    all_users = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    scoped = visible_users_for_actor(actor, all_users)
    uid_set = {u.id for u in scoped}
    users_by_id = {u.id: u for u in scoped}

    summaries = [
        s for s in (await db.execute(select(MeetingSummary).order_by(MeetingSummary.meeting_date.desc()).limit(30))).scalars().all()
        if s.user_id in uid_set
    ]
    tasks = [t for t in (await db.execute(select(Task))).scalars().all() if t.assignee_id in uid_set]
    done = sum(1 for t in tasks if t.status == "Completed")
    pend = sum(1 for t in tasks if t.status != "Completed")
    today = utcnow().date()
    overdue = sum(1 for t in tasks if t.status != "Completed" and t.deadline and ensure_utc(t.deadline).date() < today)

    blockers = []
    for s in summaries[:8]:
        for b in json.loads(s.blockers or "[]"):
            u = users_by_id.get(s.user_id)
            blockers.append(f"{u.full_name if u else 'Team'}: {b}")

    highlights = [
        f"{users_by_id[s.user_id].full_name if s.user_id in users_by_id else 'Member'} reported {len(json.loads(s.completed_work or '[]'))} completed and {len(json.loads(s.pending_work or '[]'))} pending item(s)."
        for s in summaries[:4]
    ]
    script = (
        f"TaskMeet 60-Second Executive Digest for {actor.department or 'All Teams'}. "
        f"We recorded {len(summaries)} stand-up update(s). "
        f"Team progress stands at {done} completed tasks and {pend} open tasks"
        + (f", with {overdue} delayed task(s) needing attention. " if overdue else ". ")
        + (" ".join(highlights) + " " if highlights else "")
        + (f"Key blockers reported: {'; '.join(blockers[:3])}." if blockers else "No urgent blockers flagged today.")
    )
    return {
        "digest_script": script.strip(),
        "estimated_duration_seconds": min(60, max(12, round(len(script.split()) / 2.2))),
        "updates_count": len(summaries),
        "blockers": blockers[:5],
    }
