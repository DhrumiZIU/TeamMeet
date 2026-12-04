"""
app/api/live.py
Real-time WebSocket live detection (4s sliding window, 1s step, majority vote)
AND multi-speaker meeting diarization + per-speaker English translation & auto-task assignment.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.identify import _persist_summary_and_tasks
from app.config.settings import get_config, get_strings
from app.core.audio.decode import decode_audio_bytes, find_ffmpeg, normalize_loudness, resample_audio
from app.core.audio.preprocess import _highpass_filter, process_audio_bytes
from app.core.audio.vad import detect_speech
from app.core.embedding.template_manager import load_enrolled_templates
from app.core.live.diarization import diarize_audio
from app.core.live.stream_tracker import LiveSpeakerPipeline, extract_latest_turn_audio
from app.core.live.voting import SlidingWindowVoter
from app.core.matching.decision import UNKNOWN_PROMPT_EN
from app.core.audio.quality import evaluate_quality
from app.core.security.audit import write_audit
from app.core.security.auth import decode_access_token, get_current_user, require_meeting_manager
from app.db.models import RoleEnum, Task, User
from app.db.session import AsyncSessionLocal, get_db
from app.services.whisper_service import transcribe_to_english
from app.services.work_summarizer import (
    extract_spoken_name_candidate,
    format_duration_label,
    match_user_by_spoken_name,
    summarize_work_update,
)

router = APIRouter(tags=["live"])


def _merge_speaker_turns(texts: List[str]) -> str:
    """Merge chronological utterances spoken by one speaker cleanly across the meeting."""
    cleaned: List[str] = []
    for raw in texts:
        t = " ".join((raw or "").strip().split())
        if not t:
            continue
        if cleaned and cleaned[-1].rstrip(".!?").lower() == t.rstrip(".!?").lower():
            continue
        if t[-1] not in ".!?":
            t += "."
        cleaned.append(t)
    return " ".join(cleaned).strip()


def _apply_live_speaker_hints(segments: list, live_hints_json: Optional[str], users_by_id: Dict[str, User]) -> None:
    """Use verified real-time /live WebSocket locks to rescue overlapping unidentified diarization turns."""
    if not live_hints_json:
        return
    try:
        hints = json.loads(live_hints_json)
    except Exception:
        return
    if not isinstance(hints, list) or not hints:
        return

    verified = []
    for h in hints:
        if not isinstance(h, dict):
            continue
        uid = h.get("speaker_id")
        u = users_by_id.get(uid) if uid else None
        if not u:
            continue
        try:
            hs = float(h.get("start_sec", 0.0))
            he = float(h.get("end_sec", hs + 2.0))
            conf = float(h.get("confidence_pct", 0.0))
        except (TypeError, ValueError):
            continue
        if conf >= 72.0 and he >= hs:
            verified.append((hs, max(he, hs + 1.0), u, conf))

    if not verified:
        return

    # ── Cluster-level vote ───────────────────────────────────────────────────
    # The live stream watched each speaker for the whole meeting and, with the sticky lock, only
    # reports an identity it held across several windows. Diarization, by contrast, judges each
    # cluster from one averaged embedding. So rather than patching segment by segment, every live
    # lock votes for the CLUSTER it overlaps, weighted by how long it overlapped and how sure it
    # was. One confident, sustained live identification then names every turn of that cluster.
    votes: Dict[int, Dict[str, float]] = {}
    for seg in segments:
        cid = int(getattr(seg, "cluster_id", -1))
        for hs, he, u, conf in verified:
            ov = min(seg.end_sec, he) - max(seg.start_sec, hs)
            if ov <= 0:
                continue
            votes.setdefault(cid, {})
            prev_w, prev_best = votes[cid].get(u.id, (0.0, 0.0))
            votes[cid][u.id] = (prev_w + ov * (conf / 100.0), max(prev_best, conf))

    cluster_owner: Dict[int, tuple] = {}
    for cid, tally in votes.items():
        ranked = sorted(tally.items(), key=lambda kv: -kv[1][0])
        top_id, (top_w, top_conf) = ranked[0]
        second_w = ranked[1][1][0] if len(ranked) > 1 else 0.0
        # Require a clear winner: at least 1.2 s of weighted agreement and a 1.5x lead, so a couple
        # of stray frames during a hand-off cannot rename somebody else's whole turn.
        if top_w >= 1.2 and (second_w == 0.0 or top_w >= 1.5 * second_w):
            u = users_by_id.get(top_id)
            if u:
                cluster_owner[cid] = (u, top_conf)

    for seg in segments:
        cid = int(getattr(seg, "cluster_id", -1))
        owner = cluster_owner.get(cid)
        if owner:
            u, live_conf = owner
            already_sure = seg.identified and seg.speaker_id and float(seg.confidence_pct or 0.0) >= 80.0
            # Report the confidence the live stream actually had, not a placeholder — this number
            # is shown to the manager and decides what gets flagged for review.
            carried = round(float(live_conf), 1)
            # Fill in an unknown, or correct a shaky guess the live stream disagrees with.
            if not seg.identified or not seg.speaker_id or (seg.speaker_id != u.id and not already_sure):
                seg.speaker_id = u.id
                seg.speaker_name = u.full_name
                seg.identified = True
                seg.confidence_pct = max(float(seg.confidence_pct or 0.0), carried)
                seg.low_confidence = False
                continue
            if seg.speaker_id == u.id:
                seg.confidence_pct = max(float(seg.confidence_pct or 0.0), carried)
                seg.low_confidence = False
                continue

        # Fall back to the original per-segment rescue for anything still unnamed.
        if seg.identified and seg.speaker_id:
            continue
        best_u = None
        best_overlap = 0.0
        best_conf = 0.0
        for hs, he, u, conf in verified:
            ov = min(seg.end_sec, he) - max(seg.start_sec, hs)
            if ov > best_overlap:
                best_overlap = ov
                best_u = u
                best_conf = conf
        if best_u and best_overlap >= 0.45:
            seg.speaker_id = best_u.id
            seg.speaker_name = best_u.full_name
            seg.identified = True
            seg.confidence_pct = max(float(seg.confidence_pct or 0.0), round(best_conf, 1))
            seg.low_confidence = False


@router.post("/live/diarize-meeting")
async def diarize_multi_speaker_meeting(
    request: Request,
    file: UploadFile = File(...),
    language_hint: Optional[str] = Form("auto"),
    auto_assign: bool = Form(True),
    stage_as_draft: bool = Form(False),
    review_mode: bool = Form(False),
    meeting_title: Optional[str] = Form(None),
    asr_model: Optional[str] = Form(None),
    live_hints_json: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_meeting_manager),
):
    """
    Process a multi-speaker stand-up recording (live recorded or uploaded):
    1. Runs Silero VAD + sliding ECAPA embeddings + Agglomerative Clustering (NO gated models).
    2. Labels every speaking turn by employee name or 'Unknown Speaker N', flagging overlaps.
    3. Merges ALL utterances per speaker chronologically across interleaved turns.
    4. Generates separate per-speaker English summaries & assigns (or stages as draft) tasks!
    """
    t0 = time.perf_counter()
    cfg = get_config()
    content = await file.read()
    if len(content) > int(cfg["app"]["upload_size_limit_mb"]) * 1024 * 1024:
        raise HTTPException(413, "Audio file too large.")

    hint = None if (not language_hint or language_hint == "auto") else language_hint.lower()

    try:
        prep = process_audio_bytes(
            content,
            filename=file.filename or "meeting.webm",
            min_speech_seconds=2.0,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))

    if "SILENCE_ONLY" in prep.quality.reason_codes:
        raise HTTPException(422, "Meeting recording appears silent.")

    templates = await load_enrolled_templates(db)
    from app.services.meetings.settings_store import asr_request_context
    # include_vocab is now always on. It used to be limited to review_mode, so an ordinary live
    # meeting was transcribed without the team's own names — "Dhrumi" came back as "DrewMe" and the
    # person named in a spoken instruction never matched a real assignee.
    _asr_ctx = await asr_request_context(db, model_override=asr_model, include_vocab=True)

    def _run_diarization():
        # Whole-meeting diarization is minutes of CPU work. Running it inline froze the single
        # uvicorn event loop for that entire time, so every other request — including the browser's
        # own polling — timed out and the app looked dead. The ContextVar scope is entered inside
        # the worker thread so the model/vocabulary overrides apply to the work that runs here.
        with _asr_ctx:
            return diarize_audio(
                prep.clean_audio, sr=prep.sample_rate, templates=templates, language_hint=hint
            )

    segments = await asyncio.to_thread(_run_diarization)

    all_active = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
    users_by_id = {u.id: u for u in all_active}
    _apply_live_speaker_hints(segments, live_hints_json, users_by_id)

    if review_mode:
        return await _diarize_into_review(request, db, current_user, prep, segments, meeting_title, asr_model, t0)

    # Aggregate English speech per speaker chronologically for clean per-person summary + task assignment/staging
    per_speaker_texts: Dict[str, List[str]] = {}
    per_speaker_langs: Dict[str, str] = {}
    per_speaker_conf: Dict[str, float] = {}
    delegated_utterances: List[tuple] = []
    unknown_turns: List[dict] = []

    def _allowed_target(u: Optional[User]) -> bool:
        if not u:
            return False
        if current_user.role == RoleEnum.sub_manager and u.department != current_user.department:
            return False
        return True

    should_persist = bool(auto_assign or stage_as_draft)

    for seg in segments:
        if seg.identified and seg.speaker_id:
            per_speaker_texts.setdefault(seg.speaker_id, []).append(seg.english_text)
            per_speaker_langs[seg.speaker_id] = seg.source_language
            per_speaker_conf[seg.speaker_id] = max(per_speaker_conf.get(seg.speaker_id, 0.0), seg.confidence_pct)
        else:
            matched_delegated = False
            if should_persist and (seg.english_text or "").strip():
                spoken_cand, rem = extract_spoken_name_candidate(seg.english_text)
                if spoken_cand:
                    u_named = match_user_by_spoken_name(spoken_cand, all_active)
                    if _allowed_target(u_named):
                        seg.speaker_id = u_named.id
                        seg.speaker_name = u_named.full_name
                        seg.identified = True
                        per_speaker_texts.setdefault(u_named.id, []).append((rem or seg.english_text).strip())
                        per_speaker_langs[u_named.id] = seg.source_language
                        per_speaker_conf[u_named.id] = max(per_speaker_conf.get(u_named.id, 0.0), seg.confidence_pct or 80.0)
                        matched_delegated = True
                if not matched_delegated:
                    preview = summarize_work_update(seg.english_text)
                    delegated_users = [
                        match_user_by_spoken_name(it.assignee_name, all_active)
                        for it in preview.tasks
                        if getattr(it, "assignee_name", None)
                    ]
                    first_target = next((u for u in delegated_users if _allowed_target(u)), None)
                    if first_target:
                        delegated_utterances.append((first_target, seg))
                        matched_delegated = True

            if not matched_delegated:
                unknown_turns.append({
                    "speaker_label": seg.speaker_name,
                    "start_sec": seg.start_sec,
                    "end_sec": seg.end_sec,
                    "english_text": seg.english_text,
                    "source_language": seg.source_language,
                    "spoken_prompt": get_strings("en").get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN),
                })

    for target_u, seg in delegated_utterances:
        seg.credited = True  # its tasks are staged under target_u — don't re-propose it in Meetings & Review
        per_speaker_texts.setdefault(target_u.id, []).append(seg.english_text.strip())
        per_speaker_langs.setdefault(target_u.id, seg.source_language)
        per_speaker_conf[target_u.id] = max(per_speaker_conf.get(target_u.id, 0.0), seg.confidence_pct or 80.0)

    speaker_summaries = []
    if should_persist:
        draft_mode = bool(stage_as_draft)
        for uid, texts in per_speaker_texts.items():
            combined = _merge_speaker_turns(texts)
            target_u = users_by_id.get(uid)
            if target_u and combined:
                persisted = await _persist_summary_and_tasks(
                    db=db,
                    target_user=target_u,
                    actor_user=current_user,
                    english_text=combined,
                    detected_lang=per_speaker_langs.get(uid, "en"),
                    speaker_confidence=per_speaker_conf.get(uid, 85.0),
                    resolution_method="diarization_voice_id",
                    as_draft=draft_mode,
                )
                speaker_summaries.append({
                    "speaker_id": target_u.id,
                    "speaker_name": target_u.full_name,
                    "department": target_u.department,
                    "teams_id": getattr(target_u, "teams_id", None) or target_u.email,
                    "turn_count": len([t for t in texts if t and t.strip()]),
                    **persisted,
                })
        speaker_summaries.extend(build_delegatee_summary_entries(speaker_summaries, users_by_id))

    # Record the finished meeting in Meetings & Review (transcript, minutes, staged tasks as accepted
    # items, unmatched speech as open proposals) so it shows up there after the meeting ends.
    meeting_id = await _record_live_meeting(
        request, db, current_user, prep, segments, speaker_summaries, meeting_title, asr_model, should_persist,
    )

    await write_audit(
        db,
        "meeting_diarized",
        actor_id=current_user.id,
        details={
            "segments": len(segments),
            "identified_speakers": len(per_speaker_texts),
            "unknown_segments": len(unknown_turns),
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    from app.core.security.biometric_privacy import minimise as _minimise_bio
    return _minimise_bio({
        "total_duration_sec": round(len(prep.raw_audio) / float(prep.sample_rate), 2),
        "segments": [
            {
                "start_sec": s.start_sec,
                "end_sec": s.end_sec,
                "speaker_id": s.speaker_id,
                "speaker_name": s.speaker_name,
                "identified": s.identified,
                "confidence_pct": s.confidence_pct,
                "raw_score": s.raw_score,
                "overlap_suspected": s.overlap_suspected,
                "low_confidence": s.low_confidence,
                "source_language": s.source_language,
                "english_text": s.english_text,
            }
            for s in segments
        ],
        "speaker_summaries": speaker_summaries,
        "unknown_turns": unknown_turns,
        "has_unknown_speakers": len(unknown_turns) > 0,
        "unknown_prompt": UNKNOWN_PROMPT_EN if unknown_turns else None,
        "meeting_id": meeting_id,
        "review_url": f"/pages/meetings.html#meeting={meeting_id}" if meeting_id else None,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }, current_user)


async def _record_live_meeting(request, db, current_user, prep, segments, speaker_summaries,
                               meeting_title, asr_model, tasks_were_staged: bool) -> Optional[str]:
    """Persist the finished live meeting into Meetings & Review. Returns the meeting id (None if no speech)."""
    from app.services import whisper_service as _ws
    from app.services.meetings import pipeline as _pipeline

    segs = _pipeline.segments_from_diarized(segments)
    if not segs:
        return None
    staged = None
    if tasks_were_staged:
        task_ids = [t.get("id") for s in speaker_summaries for t in (s.get("assigned_tasks") or []) if t.get("id")]
        staged = list((await db.execute(select(Task).where(Task.id.in_(task_ids)))).scalars().all()) if task_ids else []
        order = {tid: i for i, tid in enumerate(task_ids)}
        staged.sort(key=lambda t: order.get(t.id, 0))
    meeting = await _pipeline.create_meeting(
        db,
        current_user,
        meeting_title or "Live meeting",
        segs,
        source="live_diarize",
        language=_pipeline.dominant_language(segs),
        asr_model=_ws.resolve_model_choice(asr_model),
        duration_sec=round(len(prep.raw_audio) / float(prep.sample_rate), 2),
        request=request,
        staged_tasks=staged,
    )
    return meeting.id


async def _diarize_into_review(
    request: Request,
    db: AsyncSession,
    current_user: User,
    prep,
    segments,
    meeting_title: Optional[str],
    asr_model: Optional[str],
    t0: float,
) -> dict:
    from app.core.security.biometric_privacy import minimise as _minimise_bio
    from app.services import whisper_service as _ws
    from app.services.meetings import pipeline as _pipeline

    segs = _pipeline.segments_from_diarized(segments)
    payload = {
        "review_mode": True,
        "meeting_id": None,
        "review_url": None,
        "review_items_count": 0,
        "total_duration_sec": round(len(prep.raw_audio) / float(prep.sample_rate), 2),
        "segments": [
            {
                "start_sec": s.start_sec,
                "end_sec": s.end_sec,
                "speaker_id": s.speaker_id,
                "speaker_name": s.speaker_name,
                "identified": s.identified,
                "confidence_pct": s.confidence_pct,
                "raw_score": s.raw_score,
                "overlap_suspected": s.overlap_suspected,
                "low_confidence": s.low_confidence,
                "source_language": s.source_language,
                "english_text": s.english_text,
            }
            for s in segments
        ],
        "speaker_summaries": [],
        "unknown_turns": [],
        "has_unknown_speakers": False,
        "unknown_prompt": None,
    }
    if segs:
        meeting = await _pipeline.create_meeting(
            db,
            current_user,
            meeting_title or "Live meeting",
            segs,
            source="live_diarize",
            language=_pipeline.dominant_language(segs),
            asr_model=_ws.resolve_model_choice(asr_model),
            duration_sec=payload["total_duration_sec"],
            request=request,
        )
        from sqlalchemy import func as _func
        from app.db.models_meetings import MeetingReviewItem as _MRI

        payload["meeting_id"] = meeting.id
        payload["review_url"] = f"/pages/meetings.html#meeting={meeting.id}"
        payload["review_items_count"] = int(
            (await db.execute(select(_func.count()).select_from(_MRI).where(_MRI.meeting_id == meeting.id))).scalar_one()
        )
    await db.commit()
    payload["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return _minimise_bio(payload, current_user)


def build_delegatee_summary_entries(speaker_summaries: List[dict], users_by_id: Dict[str, User]) -> List[dict]:
    """Build per-delegatee summary entries for tasks assigned to teammates during a speaker's turn."""
    own_task_ids: Dict[str, set] = {}
    for s in speaker_summaries:
        own_task_ids.setdefault(s.get("speaker_id"), set()).update(
            t.get("id") for t in (s.get("assigned_tasks") or []) if t.get("assignee_id") == s.get("speaker_id")
        )
    entries: Dict[str, dict] = {}
    for s in speaker_summaries:
        spk_id = s.get("speaker_id")
        for t in s.get("assigned_tasks") or []:
            aid = t.get("assignee_id")
            if not aid or aid == spk_id or t.get("id") in own_task_ids.get(aid, set()):
                continue
            target = users_by_id.get(aid)
            entry = entries.get(aid)
            if entry is None:
                entry = entries[aid] = {
                    "speaker_id": aid,
                    "speaker_name": target.full_name if target else t.get("assignee_name"),
                    "department": target.department if target else None,
                    "summary_id": None,
                    "english_summary": "",
                    "english_transcript": "",
                    "completed_work": [],
                    "pending_work": [],
                    "tomorrow_plan": [],
                    "blockers": [],
                    "follow_up_questions": [],
                    "assigned_tasks": [],
                    "delegated_by": s.get("speaker_name"),
                    "delegated_by_ids": [],
                    "delegated_by_summary_ids": [],
                    "is_delegatee_entry": True,
                }
            if t.get("id") in {x.get("id") for x in entry["assigned_tasks"]}:
                continue
            entry["assigned_tasks"].append(t)
            if spk_id and spk_id not in entry["delegated_by_ids"]:
                entry["delegated_by_ids"].append(spk_id)
                if s.get("summary_id"):
                    entry["delegated_by_summary_ids"].append(s.get("summary_id"))
                names = [n for n in (entry["delegated_by"] or "").split(", ") if n]
                if s.get("speaker_name") and s.get("speaker_name") not in names:
                    names.append(s.get("speaker_name"))
                entry["delegated_by"] = ", ".join(names)
    for entry in entries.values():
        titles = "; ".join(t.get("title", "") for t in entry["assigned_tasks"])
        entry["english_summary"] = f"Delegated by {entry['delegated_by']}: {titles}."
        entry["pending_work"] = [t.get("title", "") for t in entry["assigned_tasks"] if t.get("status") != "Completed"]
    return list(entries.values())


def build_live_summary_payload(
    transcript_parts: List[str],
    speaker_name: Optional[str] = None,
    speaker_turns: Optional[Dict[str, dict]] = None,
) -> dict:
    """Build real-time structured summary + per-speaker merged summaries while meeting is in progress."""
    full_transcript = " ".join(p.strip() for p in transcript_parts if p and p.strip()).strip()
    spk_lbl = speaker_name or "Live Meeting"
    work = summarize_work_update(full_transcript, speaker_name=spk_lbl)

    per_speaker_cards: List[dict] = []
    if speaker_turns:
        for bucket in speaker_turns.values():
            merged_txt = _merge_speaker_turns(bucket.get("turns", []))
            if not merged_txt:
                continue
            b_name = bucket.get("speaker_name") or "Speaker"
            w = summarize_work_update(merged_txt, speaker_name=b_name)
            per_speaker_cards.append({
                "speaker_id": bucket.get("speaker_id"),
                "speaker_name": b_name,
                "turn_count": len(bucket.get("turns", [])),
                "merged_transcript": merged_txt,
                "english_summary": w.english_summary,
                "completed_work": w.completed_work,
                "pending_work": w.pending_work,
                "tomorrow_plan": w.tomorrow_plan,
                "blockers": w.blockers,
                "preview_tasks": [
                    {
                        "title": t.title,
                        "assignee": t.assignee_name or b_name,
                        "priority": t.priority,
                        "status": t.status,
                        "expected": format_duration_label(t.estimated_minutes),
                    }
                    for t in w.tasks
                ],
            })

    return {
        "type": "live_summary",
        "full_transcript": full_transcript,
        "english_summary": work.english_summary,
        "completed_work": work.completed_work,
        "pending_work": work.pending_work,
        "tomorrow_plan": work.tomorrow_plan,
        "completed_work_details": work.completed_work_details,
        "pending_work_details": work.pending_work_details,
        "tomorrow_plan_details": work.tomorrow_plan_details,
        "blockers": work.blockers,
        "speaker_summaries": per_speaker_cards,
        "preview_tasks": [
            {
                "title": t.title,
                "assignee": t.assignee_name or spk_lbl,
                "priority": t.priority,
                "status": t.status,
                "expected": format_duration_label(t.estimated_minutes),
            }
            for t in work.tasks
        ],
    }


class _WsAuthError(Exception):
    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code, self.reason = code, reason


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    host = websocket.headers.get("host", "")
    allowed = {o.rstrip("/") for o in get_config().get("app", {}).get("cors_origins", [])}
    allowed |= {f"http://{host}", f"https://{host}"}
    return origin.rstrip("/") in allowed


@router.post("/live/ticket")
async def issue_live_ticket(request: Request, current_user: User = Depends(require_meeting_manager)):
    """Single-use, 30-second ticket for opening the /live WebSocket (no tokens in URLs)."""
    from app.core.security import ratelimit
    from app.core.security.ws_tickets import TICKET_TTL_SECONDS, issue_ticket

    ratelimit.enforce(request, "ws_ticket", subject=current_user.id)
    payload = getattr(request.state, "token_payload", {}) or {}
    ticket = issue_ticket(
        current_user.id,
        int(getattr(current_user, "token_version", 1) or 1),
        payload.get("sid"),
        request.headers.get("origin"),
    )
    return {"ticket": ticket, "expires_in": int(TICKET_TTL_SECONDS), "ws_path": "/live"}


_extract_latest_turn_audio = extract_latest_turn_audio  # backward-compatible alias for unit tests


@router.websocket("/live")
async def live_speaker_stream(websocket: WebSocket):
    """
    Real-time WebSocket speaker stream:
      - Authenticates via ?ticket=<single-use 30 s ticket> from POST /live/ticket
        (legacy ?token=<JWT> accepted when live.allow_legacy_token_query is true)
      - Receives raw PCM float32 16kHz frames (or JSON config {"sample_rate": 48000})
      - Maintains bounded queue with backpressure + 4s sliding window / 1s step + majority voter
      - Emits stabilized speaker detection JSON events
    """
    from app.core.security.ws_tickets import consume_ticket

    live_cfg0 = get_config().get("live", {})
    sid = None
    try:
        if not _ws_origin_allowed(websocket):
            raise _WsAuthError(4403, "Origin not allowed")
        ticket = websocket.query_params.get("ticket")
        token = websocket.query_params.get("token")
        if ticket:
            data = consume_ticket(ticket)
            if not data:
                raise _WsAuthError(4401, "Invalid or expired ticket")
            if data.get("origin") and websocket.headers.get("origin") and data["origin"] != websocket.headers.get("origin"):
                raise _WsAuthError(4403, "Ticket origin mismatch")
            uid, tv_claim, sid = data["user_id"], int(data["tv"]), data.get("sid")
        elif token and bool(live_cfg0.get("allow_legacy_token_query", True)):
            try:
                payload = decode_access_token(token)
            except Exception:
                raise _WsAuthError(4401, "Unauthorized")
            uid, tv_claim, sid = payload.get("sub"), int(payload.get("tv", 1)), payload.get("sid")
            if not uid:
                raise _WsAuthError(4401, "Invalid token")
        else:
            raise _WsAuthError(4401, "Missing auth token")
    except _WsAuthError as e:
        await websocket.close(code=e.code, reason=e.reason)
        return

    async with AsyncSessionLocal() as db:
        u = (await db.execute(select(User).where(User.id == uid))).scalar_one_or_none()
        if not u or not u.is_active or (not u.voice_registered and not u.non_voice_method):
            await websocket.close(code=4403, reason="User inactive or not enrolled")
            return
        if tv_claim != int(getattr(u, "token_version", 1) or 1):
            await websocket.close(code=4401, reason="Session revoked — please log in again")
            return
        if u.role not in (RoleEnum.manager, RoleEnum.sub_manager):
            await websocket.close(code=4403, reason="Only Managers can host live stand-up streams")
            return
        templates = await load_enrolled_templates(db)
        active_users = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())
        # Team names + project keys as Whisper hotwords. The batch endpoints already do this via
        # asr_request_context; the live stream did not, so a teammate's name in live speech was
        # transcribed phonetically ("Priya" → "PREA") and never matched a real assignee.
        try:
            from app.services.meetings.settings_store import effective_vocabulary
            live_vocab = await effective_vocabulary(db)
        except Exception:  # settings/workspace tables absent → plain behaviour
            live_vocab = []

    await websocket.accept()
    cfg = get_config()
    live_cfg = cfg.get("live", {})
    # Longer window = more voice evidence per decision (steadier identity); the step controls how
    # often we re-decide. Both are clamped to a sane live range instead of a fixed ceiling.
    win_sec = max(1.6, min(float(live_cfg.get("live_window_seconds", live_cfg.get("window_seconds", 4.0))), 6.0))
    step_sec = max(0.2, min(float(live_cfg.get("live_step_seconds", 0.35)), 1.5))
    max_q = max(int(live_cfg.get("max_ws_queue", 64)), 64)
    interrupt_enabled = bool(live_cfg.get("interrupt_alert_enabled", False))
    interrupt_voice_name = str(live_cfg.get("interrupt_voice_name", "Flo (English (US))"))
    raw_lang = (websocket.query_params.get("lang") or "auto").lower()
    lang_hint = None if raw_lang == "auto" else raw_lang

    # Sticky lock: acquires on the first clearly-confident window, then holds that speaker until a
    # rival wins switch_confirm_windows in a row by switch_margin_pct — stops the identity flipping
    # back and forth mid-sentence on a single noisy frame.
    voter = SlidingWindowVoter(
        history_size=int(live_cfg.get("voting_history_size", 5)),
        min_votes=int(live_cfg.get("voting_min_votes", 2)),
        instant_conf_threshold=float(live_cfg.get("instant_lock_confidence", 74.0)),
        switch_confirm_windows=int(live_cfg.get("switch_confirm_windows", 2)),
        switch_margin_pct=float(live_cfg.get("switch_margin_pct", 6.0)),
        unknown_release_windows=int(live_cfg.get("unknown_release_windows", 4)),
    )
    tracker = LiveSpeakerPipeline()
    audio_q: asyncio.Queue = asyncio.Queue(maxsize=max_q)
    in_sr = 16000
    ring = np.zeros(0, dtype=np.float32)

    await websocket.send_json({
        "type": "ready",
        "status": "Listening...",
        "registered_speakers": len(templates),
        "window_seconds": win_sec,
        "step_seconds": step_sec,
        "interrupt_alert_enabled": interrupt_enabled,
    })

    async def _processor():
        nonlocal ring
        target_sr = 16000
        win_len = int(win_sec * target_sr)
        step_len = int(step_sec * target_sr)
        last_processed_samples = 0
        asr_buf = np.zeros(0, dtype=np.float32)
        asr_queue: asyncio.Queue = asyncio.Queue(maxsize=8)
        speech_started = False
        noise_floor = 0.0028
        last_spk = {"speaker_id": None, "speaker_name": "Listening...", "confidence_pct": 0.0}
        live_transcript_parts: List[str] = []
        live_turns_by_speaker: Dict[str, dict] = {}
        unknown_streak = 0
        silence_streak = 0
        last_alert_ts = 0.0
        stream_started_at = time.monotonic()
        last_known_ts = 0.0

        async def _emit_live_transcript(phrase: np.ndarray, spk: dict):
            nonlocal last_spk
            try:
                phrase_rms = float(np.sqrt(np.mean(phrase ** 2)))
                tr = await asyncio.to_thread(
                    transcribe_to_english,
                    normalize_loudness(phrase),
                    target_sr,
                    lang_hint,
                    None,
                    live_vocab or None,
                    True,
                )
                txt = (tr.english_text or "").strip()
                # Ignore ultra-short fragments or Whisper silence hallucinations
                if len(txt) < 3 or (phrase_rms < 0.0030 and txt.lower().strip(".!? ") in ("you", "thank you", "thanks")):
                    return

                spk_id = spk["speaker_id"] or last_spk.get("speaker_id")
                spk_name = spk["speaker_name"] if spk["speaker_id"] else (last_spk.get("speaker_name") or spk["speaker_name"])
                spk_conf = spk["confidence_pct"] if spk["speaker_id"] else float(last_spk.get("confidence_pct") or spk["confidence_pct"])
                if not spk_id:
                    cand_name, _ = extract_spoken_name_candidate(txt)
                    if cand_name:
                        matched = match_user_by_spoken_name(cand_name, active_users)
                        if matched:
                            spk_id = matched.id
                            spk_name = matched.full_name
                            spk_conf = max(spk_conf, 80.0)
                            last_spk = {"speaker_id": spk_id, "speaker_name": spk_name, "confidence_pct": spk_conf}
                # Fallback: run stateless single-shot matcher on phrase audio if still unidentified
                if not spk_id and templates and len(phrase) >= int(0.55 * target_sr):
                    hp_phrase = _highpass_filter(phrase, sr=target_sr)
                    p_vad = await asyncio.to_thread(detect_speech, hp_phrase, target_sr, 0.34)
                    if len(p_vad.speech_audio) >= int(0.48 * target_sr):
                        p_q = evaluate_quality(hp_phrase, p_vad.speech_audio, p_vad.mask, sr=target_sr, min_speech_seconds=0.48)
                        p_match = await asyncio.to_thread(
                            LiveSpeakerPipeline().evaluate_window,
                            p_vad.speech_audio,
                            hp_phrase,
                            target_sr,
                            templates,
                            p_q,
                        )
                        p_dec = p_match.decision
                        if p_dec.identified and p_dec.matched_user_id:
                            spk_id = p_dec.matched_user_id
                            spk_name = p_dec.matched_full_name
                            spk_conf = p_dec.confidence_pct
                            last_spk = {"speaker_id": spk_id, "speaker_name": spk_name, "confidence_pct": spk_conf}

                live_transcript_parts.append(txt)
                spk_key = str(spk_id or spk_name or "Speaker")
                bucket = live_turns_by_speaker.setdefault(
                    spk_key,
                    {"speaker_id": spk_id, "speaker_name": spk_name, "turns": []},
                )
                if spk_id and not bucket.get("speaker_id"):
                    bucket["speaker_id"] = spk_id
                if spk_name and spk_name not in ("Listening...", "Silence", "Speaker"):
                    bucket["speaker_name"] = spk_name
                bucket["turns"].append(txt)

                await websocket.send_json({
                    "type": "live_transcript",
                    "speaker_id": spk_id,
                    "speaker_name": spk_name,
                    "confidence_pct": spk_conf,
                    "source_language": tr.detected_language,
                    "english_text": txt,
                })
                summary_speaker = spk_name if spk_name not in ("Listening...", "Silence", "Speaker") else "Live Meeting"
                payload = build_live_summary_payload(
                    live_transcript_parts,
                    speaker_name=summary_speaker,
                    speaker_turns=live_turns_by_speaker,
                )
                await websocket.send_json(payload)
            except Exception:
                pass

        async def _asr_worker():
            while True:
                item = await asr_queue.get()
                if item is None:
                    break
                phrase, spk = item
                await _emit_live_transcript(phrase, spk)

        asr_worker_task = asyncio.create_task(_asr_worker())

        try:
            while True:
                chunk = await audio_q.get()
                if chunk is None:
                    break
                ring = np.concatenate([ring, chunk])
                asr_buf = np.concatenate([asr_buf, chunk])
                # Tight 2.8s rolling acoustic buffer + 6s rolling buffer for live Whisper
                if len(ring) > int(target_sr * 2.8):
                    ring = ring[-int(target_sr * 2.8):]
                if len(asr_buf) > target_sr * 6:
                    asr_buf = asr_buf[-target_sr * 6:]
                last_processed_samples += len(chunk)

                if len(ring) >= int(0.55 * target_sr) and last_processed_samples >= step_len:
                    last_processed_samples = 0
                    window = ring[-min(len(ring), win_len):]
                    hp_win = _highpass_filter(window, sr=target_sr)
                    vad = await asyncio.to_thread(detect_speech, hp_win, target_sr, 0.34)
                    turn_speech = extract_latest_turn_audio(hp_win, vad, target_sr, pause_gap_sec=0.30)
                    q_rep = evaluate_quality(hp_win, turn_speech, vad.mask, sr=target_sr, min_speech_seconds=0.50)

                    win_rms = float(np.sqrt(np.mean(hp_win ** 2))) if len(hp_win) else 0.0
                    is_non_speech = (
                        len(turn_speech) < int(0.50 * target_sr)
                        or win_rms < 0.0018
                        or "SILENCE_ONLY" in q_rep.reason_codes
                    )
                    if is_non_speech:
                        silence_streak += 1
                        full_win_silent = (not vad.segments) or (len(turn_speech) < int(0.22 * target_sr))
                        if silence_streak >= 3 or (full_win_silent and win_rms < 0.0028):
                            voter.reset()
                            last_spk = {"speaker_id": None, "speaker_name": "Listening...", "confidence_pct": 0.0}
                            unknown_streak = 0
                        if silence_streak >= 6 or (full_win_silent and silence_streak >= 2):
                            tracker.reset_active_turn()
                        await websocket.send_json({
                            "type": "speaker_update",
                            "status": "Listening...",
                            "speaker_name": "Silence",
                            "confidence_pct": 0.0,
                            "decision": "SILENCE",
                            "match_mode": "silence",
                            "session_speakers": tracker.roster_snapshot(),
                        })
                    else:
                        silence_streak = 0
                        match = await asyncio.to_thread(
                            tracker.evaluate_window,
                            turn_speech,
                            hp_win,
                            target_sr,
                            templates,
                            q_rep,
                        )
                        # Only a CONFIRMED hand-off (the voice physically changed mid-window) drops
                        # the lock. `speaker_diverged` is a softer signal — it is passed to the voter
                        # as a hand-off hint so a challenger can take over in one window, rather than
                        # resetting the lock and bouncing the UI back to "Listening...".
                        if match.handoff_detected:
                            voter.reset()
                        if match.handoff_detected and match.trim_ring_samples > 0 and len(ring) > match.trim_ring_samples:
                            ring = ring[-match.trim_ring_samples:]

                        dec = match.decision
                        now_m = time.monotonic()
                        # Is this non-match solid evidence of an un-enrolled voice, rather than a
                        # momentary quality dip? Enough clean speech + a score far below the
                        # threshold = yes, so the sticky lock must release now instead of captioning
                        # a stranger under the previous speaker's name.
                        reliable_unknown = (
                            dec.decision != "ACCEPT"
                            and match.speech_seconds >= 0.80
                            and float(match.snr_db or 0.0) >= 6.0
                            and float(dec.raw_score or 0.0) < 0.45
                        )
                        voted = voter.push(
                            dec.matched_user_id,
                            dec.matched_full_name or "Unknown Speaker",
                            dec.decision,
                            dec.confidence_pct,
                            handoff=bool(match.handoff_detected or match.speaker_diverged),
                            unknown_is_reliable=reliable_unknown,
                        )
                        if voted.decision == "ACCEPT":
                            unknown_streak = 0
                            last_known_ts = now_m
                            last_spk = {
                                "speaker_id": voted.speaker_id,
                                "speaker_name": voted.speaker_name,
                                "confidence_pct": voted.confidence_pct,
                            }
                        else:
                            # Only count sustained clearly un-enrolled speech toward Do-Not-Disturb alert
                            genuinely_unknown = (
                                (now_m - stream_started_at) >= 3.0
                                and (last_known_ts == 0.0 or (now_m - last_known_ts) >= 2.2)
                                and voted.decision == "UNKNOWN_SPEAKER"
                                and match.speech_seconds >= 1.15
                                and dec.raw_score < 0.40
                                and tracker.active_speaker_id is None
                            )
                            unknown_streak = (unknown_streak + 1) if genuinely_unknown else 0
                            last_spk = {
                                "speaker_id": None,
                                "speaker_name": voted.speaker_name or "Unknown Speaker",
                                "confidence_pct": voted.confidence_pct,
                            }

                        await websocket.send_json({
                            "type": "speaker_update",
                            "status": "DETECTED" if voted.decision == "ACCEPT" else "Listening...",
                            "speaker_id": voted.speaker_id,
                            "speaker_name": voted.speaker_name,
                            "decision": voted.decision,
                            "confidence_pct": voted.confidence_pct,
                            "votes": voted.votes,
                            "window_count": voted.window_count,
                            "locked": voted.locked,
                            "challenger_name": voted.challenger_name,
                            "challenger_streak": voted.challenger_streak,
                            "spoof_risk": match.spoof_risk,
                            "reason_codes": dec.reason_codes,
                            "match_mode": match.match_mode,
                            "handoff_detected": match.handoff_detected,
                            "runner_up": match.runner_up,
                            "snr_db": match.snr_db,
                            "speech_seconds": match.speech_seconds,
                            "session_speakers": match.session_speakers,
                        })

                        if interrupt_enabled and unknown_streak >= 6 and (now_m - last_alert_ts) >= 15.0:
                            unknown_streak = 0
                            last_alert_ts = now_m
                            await websocket.send_json({
                                "type": "interrupt_alert",
                                "speaker_name": voted.speaker_name,
                                "message": "Excuse me, please do not disturb and keep background noise low.",
                                "voice": interrupt_voice_name,
                            })

                # Instant VAD-guided speech detection + zero-drop utterance queue for real-time transcription
                tail_len = min(len(asr_buf), int(0.32 * target_sr))
                tail_rms = float(np.sqrt(np.mean(asr_buf[-tail_len:] ** 2))) if tail_len else 0.0
                body_rms = float(np.sqrt(np.mean(asr_buf ** 2))) if len(asr_buf) else 0.0
                body_peak = float(np.max(np.abs(asr_buf))) if len(asr_buf) else 0.0
                pause_thresh = max(0.0030, min(0.011, noise_floor * 1.75))
                has_voice = body_peak >= 0.009 and (
                    body_rms >= max(0.0020, noise_floor * 1.35) or tail_rms >= pause_thresh
                )

                if not has_voice:
                    if tail_rms > 0.0:
                        noise_floor = 0.90 * noise_floor + 0.10 * min(tail_rms, 0.008)
                    if speech_started and len(asr_buf) >= int(0.60 * target_sr):
                        phrase = asr_buf.copy()
                        asr_buf = np.zeros(0, dtype=np.float32)
                        speech_started = False
                        if asr_queue.full():
                            try:
                                asr_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                pass
                        await asr_queue.put((phrase, dict(last_spk)))
                    elif len(asr_buf) >= int(0.60 * target_sr):
                        # Trim dead leading silence while keeping a 0.16s pre-roll so word onset isn't clipped
                        asr_buf = asr_buf[-int(0.16 * target_sr):]
                        speech_started = False
                else:
                    if not speech_started:
                        speech_started = True
                        try:
                            await websocket.send_json({
                                "type": "listening_state",
                                "speaking": True,
                                "speaker_name": last_spk.get("speaker_name") or "Listening...",
                            })
                        except Exception:
                            pass
                    pause_ready = len(asr_buf) >= int(0.65 * target_sr) and tail_rms < pause_thresh
                    dip_ready = len(asr_buf) >= int(1.55 * target_sr) and tail_rms < (body_rms * 0.65)
                    cap_ready = len(asr_buf) >= int(2.25 * target_sr)
                    if pause_ready or dip_ready or cap_ready:
                        phrase = asr_buf.copy()
                        asr_buf = np.zeros(0, dtype=np.float32)
                        speech_started = False
                        if asr_queue.full():
                            try:
                                asr_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                pass
                        await asr_queue.put((phrase, dict(last_spk)))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            try:
                await websocket.send_json({"type": "error", "detail": str(exc)})
            except Exception:
                pass
        finally:
            try:
                asr_queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
            if not asr_worker_task.done():
                asr_worker_task.cancel()
                try:
                    await asr_worker_task
                except Exception:
                    pass

    worker = asyncio.create_task(_processor())
    max_frame = int(live_cfg.get("max_frame_bytes", 262144))
    max_text = int(live_cfg.get("max_text_frame_bytes", 4096))
    max_fps = int(live_cfg.get("max_frames_per_second", 60))
    max_bps = int(live_cfg.get("max_bytes_per_second", 2_000_000))
    win_start, win_frames, win_bytes = time.monotonic(), 0, 0
    try:
        while True:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                break
            now_m = time.monotonic()
            if now_m - win_start >= 1.0:
                win_start, win_frames, win_bytes = now_m, 0, 0
            size = len(msg.get("bytes") or b"") + len((msg.get("text") or "").encode())
            win_frames += 1
            win_bytes += size
            if (msg.get("bytes") and size > max_frame) or (msg.get("text") and size > max_text):
                await websocket.close(code=1009, reason="Frame too large")
                break
            if win_frames > max_fps or win_bytes > max_bps:
                await websocket.close(code=1008, reason="Rate limit exceeded")
                break
            if "text" in msg and msg["text"]:
                try:
                    data = json.loads(msg["text"])
                    if "sample_rate" in data:
                        in_sr = max(8000, min(96000, int(data["sample_rate"])))
                except Exception:
                    pass
            elif "bytes" in msg and msg["bytes"]:
                pcm = np.frombuffer(msg["bytes"], dtype=np.float32).copy()
                if in_sr != 16000:
                    pcm = resample_audio(pcm, in_sr, 16000)
                if audio_q.full():
                    try:
                        audio_q.get_nowait()  # drop oldest chunk under backpressure
                    except asyncio.QueueEmpty:
                        pass
                await audio_q.put(pcm)
    except WebSocketDisconnect:
        pass
    finally:
        await audio_q.put(None)
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


_RECORDINGS_ROOT = Path("data/recordings").resolve()


def _safe_rec_path(date_str: str, filename: str) -> Path:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        raise HTTPException(400, "Invalid date format")
    if not re.match(r"^[A-Za-z0-9_.-]+$", filename) or ".." in filename:
        raise HTTPException(400, "Invalid filename")
    target = (_RECORDINGS_ROOT / date_str / filename).resolve()
    if not str(target).startswith(str(_RECORDINGS_ROOT)):
        raise HTTPException(403, "Invalid path")
    return target


@router.post("/live/recordings")
async def save_dated_recording(
    request: Request,
    file: UploadFile = File(...),
    mode: str = Form("speaker"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_meeting_manager),
):
    """Save a stand-up or live meeting audio recording organized by date (data/recordings/YYYY-MM-DD/)."""
    raw = await file.read()
    if not raw:
        raise HTTPException(422, "Empty recording")
    if len(raw) > 50 * 1024 * 1024:
        raise HTTPException(413, "Recording exceeds 50 MB limit")

    now = datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H%M%S")
    safe_mode = "meeting" if mode == "meeting" else "speaker"
    ext = Path(file.filename or "recording.webm").suffix.lower()
    if ext not in (".webm", ".wav", ".mp3", ".ogg", ".m4a"):
        ext = ".webm"

    out_dir = _RECORDINGS_ROOT / date_str
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"TaskMeet_{safe_mode}_{date_str}_{time_str}{ext}"
    target = _safe_rec_path(date_str, fname)
    target.write_bytes(raw)

    await write_audit(
        db,
        "dated_recording_saved",
        actor_id=current_user.id,
        details={"date": date_str, "filename": fname, "bytes": len(raw)},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {
        "date": date_str,
        "filename": fname,
        "mode": safe_mode,
        "size_kb": round(len(raw) / 1024.0, 1),
        "download_url": f"/live/recordings/{date_str}/{fname}",
    }


@router.get("/live/recordings")
async def list_dated_recordings(current_user: User = Depends(require_meeting_manager)):
    """List saved stand-up/meeting recordings grouped by date (newest first)."""
    items = []
    if _RECORDINGS_ROOT.exists():
        for day_dir in sorted(_RECORDINGS_ROOT.iterdir(), reverse=True):
            if not day_dir.is_dir():
                continue
            for f in sorted(day_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                if f.is_file():
                    st = f.stat()
                    items.append({
                        "date": day_dir.name,
                        "filename": f.name,
                        "size_kb": round(st.st_size / 1024.0, 1),
                        "created_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "download_url": f"/live/recordings/{day_dir.name}/{f.name}",
                    })
    return {"items": items[:50]}


@router.get("/live/recordings/{date_str}/{filename}")
async def get_dated_recording(
    date_str: str,
    filename: str,
    current_user: User = Depends(require_meeting_manager),
):
    target = _safe_rec_path(date_str, filename)
    if not target.exists():
        raise HTTPException(404, "Recording not found")
    return FileResponse(path=str(target), filename=filename)


@router.delete("/live/recordings/{date_str}/{filename}")
async def delete_dated_recording(
    date_str: str,
    filename: str,
    current_user: User = Depends(require_meeting_manager),
):
    target = _safe_rec_path(date_str, filename)
    if not target.exists():
        raise HTTPException(404, "Recording not found")
    os.remove(target)
    return {"detail": "Deleted"}


_VOICE_PROMPTS = {
    "interrupt": "Excuse me, please do not disturb and keep the room quiet while the speaker continues.",
    "wake_ack": "Yes, starting your live TaskMeet session now.",
}

_WAKE_TRIGGER_RE = re.compile(
    r"\b(?:ok|okay|o\.?k\.?|hey)[\s,.!-]+(?:task[\s-]*mee[a-z]*|task[\s-]*mate|task[\s-]*meat|test[\s-]*meet|ask[\s-]*meet)\b|\bstart\s+(?:the\s+)?live\s+(?:stream\s+)?meeting\b",
    re.IGNORECASE,
)


@router.get("/live/tts-status")
async def get_tts_status(current_user: User = Depends(get_current_user)):
    """Which free local neural voices are installed (Kokoro / Piper / eSpeak)."""
    from app.services.tts_service import tts_status
    return tts_status()


@router.get("/live/speak")
async def speak_text(
    text: str,
    language: str = "en",
    voice: Optional[str] = None,
    current_user: User = Depends(get_current_user),
):
    """
    Speak arbitrary text with a free LOCAL neural voice (Kokoro-82M for English, Piper for Hindi /
    Gujarati), returning WAV audio. 204 when no local provider is installed — the browser then uses
    its own speechSynthesis, so the AI host always has a voice.
    """
    from app.services.tts_service import synthesize
    body = (text or "").strip()
    if not body:
        raise HTTPException(status_code=422, detail="text is required")
    if len(body) > 1200:
        body = body[:1200]
    lang = (language or "en").lower()
    if lang not in ("en", "hi", "gu"):
        lang = "en"
    speech = await asyncio.to_thread(synthesize, body, lang, voice, None)
    if speech is None:
        return Response(status_code=204)
    return Response(
        content=speech.wav_bytes,
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "X-TTS-Provider": speech.provider,
            "X-TTS-Voice": speech.voice,
        },
    )


@router.get("/live/voice-prompt")
async def get_soft_female_voice_prompt(
    prompt_type: str = "interrupt",
    current_user: User = Depends(get_current_user),
):
    """
    Generate/serve a gentle local female voice audio clip (macOS 'Flo' / 'Samantha' or
    Windows System.Speech female voice), cached under data/temp (zero paid cloud TTS).
    """
    safe_type = "wake_ack" if prompt_type == "wake_ack" else "interrupt"
    text = _VOICE_PROMPTS[safe_type]
    cfg = get_config()
    voice_name = str(cfg.get("live", {}).get("interrupt_voice_name", "Flo (English (US))"))
    cache_dir = Path("data/temp").resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    wav_path = cache_dir / f"tm_flo_{safe_type}.wav"
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    if not wav_path.exists():
        raw_path = cache_dir / f"tm_flo_{safe_type}.{'wav' if os.name == 'nt' else 'aiff'}"
        raw_wav_tmp = cache_dir / f"tm_flo_{safe_type}_raw.wav"
        try:
            synth_ok = False
            if sys.platform == "darwin":
                for vname in (voice_name, "Samantha"):
                    say_res = subprocess.run(
                        ["say", "-v", vname, "-r", "162", "-o", str(raw_path), text],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if say_res.returncode == 0 and raw_path.exists():
                        synth_ok = True
                        break
            elif os.name == "nt":
                ps_script = (
                    "Add-Type -AssemblyName System.Speech; "
                    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                    "$s.Rate = -1; "
                    "try { $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Female) } catch {}; "
                    f"$s.SetOutputToWaveFile('{str(raw_wav_tmp).replace(chr(39), chr(39)*2)}'); "
                    f"$s.Speak('{text.replace(chr(39), chr(39)*2)}'); "
                    "$s.Dispose()"
                )
                ps_res = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    timeout=12,
                    creationflags=no_win,
                )
                if ps_res.returncode == 0 and raw_wav_tmp.exists():
                    raw_path = raw_wav_tmp
                    synth_ok = True

            if synth_ok and raw_path.exists():
                ff = find_ffmpeg()
                subprocess.run(
                    [ff, "-y", "-loglevel", "error", "-i", str(raw_path), "-af", "volume=0.82", "-ac", "1", "-ar", "22050", str(wav_path)],
                    check=True,
                    timeout=15,
                    creationflags=no_win,
                )
        except Exception:
            pass
        finally:
            for tmp_p in (cache_dir / f"tm_flo_{safe_type}.aiff", raw_wav_tmp):
                try:
                    tmp_p.unlink(missing_ok=True)
                except OSError:
                    pass

    if wav_path.exists():
        return FileResponse(path=str(wav_path), media_type="audio/wav", filename=wav_path.name)
    return Response(status_code=204)


@router.post("/live/check-wake")
async def check_wake_phrase(
    file: UploadFile = File(...),
    current_user: User = Depends(require_meeting_manager),
):
    """
    100% local hands-free wake-word detector ('OK TaskMeet') for Manager Live Stream Meeting.
    Only active when Admin has enabled live.ok_taskmeet_wake_enabled in Settings.
    """
    cfg = get_config()
    if not bool(cfg.get("live", {}).get("ok_taskmeet_wake_enabled", False)):
        return {"enabled": False, "wake_detected": False, "transcript": ""}

    raw = await file.read()
    if len(raw) < 256:
        return {"enabled": True, "wake_detected": False, "transcript": ""}
    try:
        pcm, sr = decode_audio_bytes(raw, filename=file.filename or "wake.webm", target_sr=16000)
    except Exception:
        return {"enabled": True, "wake_detected": False, "transcript": ""}

    if len(pcm) < 4000 or float(np.sqrt(np.mean(pcm ** 2))) < 0.006:
        return {"enabled": True, "wake_detected": False, "transcript": ""}

    tr = await asyncio.to_thread(transcribe_to_english, normalize_loudness(pcm), sr, "en")
    txt = (tr.english_text or "").strip()
    detected = bool(_WAKE_TRIGGER_RE.search(txt))
    return {"enabled": True, "wake_detected": detected, "transcript": txt}
