"""
app/api/meetings.py — Phase 4 "Voice AI and meetings" (auto-registered by app/main.py).

  Meetings are created by HOSTS only (manager / sub_manager — scope.can_host_meeting; Admin never hosts)
  from an audio upload (diarize + Faster-Whisper with model/vocabulary/language overrides) or a pasted
  transcript. Extracted actions land in a human-in-the-loop Review panel; only ACCEPTED items become Tasks.

Visibility follows scope.py (see app/services/meetings/access.py); out-of-scope ids → 404; the auditor
is read-only (deny_read_only on every write); exports need step-up. Raw audio is never persisted.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security import ratelimit
from app.core.security.audit import write_audit
from app.core.security.auth import require_roles, require_step_up, utcnow
from app.core.security.biometric_privacy import minimise
from app.core.security.scope import can_host_meeting, can_view_user, deny_read_only, scope_users
from app.core.security.uploads import AUDIO_EXTS, check_audio_bytes, sanitize_display_name
from app.db.models import RoleEnum, User
from app.db.models_meetings import Meeting, MeetingReviewItem, MeetingTranscriptSegment
from app.db.session import get_db
from app.services import whisper_service
from app.services.meetings import access, export as export_svc, minutes as minutes_svc, pipeline, review as review_svc
from app.services.meetings import settings_store
from app.services.work_summarizer import match_user_by_spoken_name

router = APIRouter(prefix="/meetings", tags=["meetings"])

R = RoleEnum
ALL_ROLES = require_roles(R.employee, R.sub_manager, R.manager, R.admin, R.auditor)
LANGS = ("auto", "en", "hi", "gu")


def _cfg() -> dict:
    return get_config().get("meetings", {}) or {}


def _dup_threshold() -> float:
    return float(_cfg().get("duplicate_threshold", 0.82))


def _require_host(actor: User) -> None:
    deny_read_only(actor)
    if not can_host_meeting(actor):
        raise HTTPException(status_code=403, detail="Only managers and sub-managers can host meetings (Admin never hosts).")


def _parse_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid date; use ISO 8601 (YYYY-MM-DD or YYYY-MM-DDTHH:MM).")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _snippet(text: str, terms: List[str], width: int = 90) -> str:
    low = (text or "").lower()
    pos = -1
    for t in terms:
        pos = low.find(t)
        if pos >= 0:
            break
    if pos < 0:
        return (text or "")[: width * 2]
    start = max(0, pos - width)
    end = min(len(text), pos + width)
    return ("…" if start else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")


async def _names(db: AsyncSession) -> dict:
    return await pipeline.user_names(db)


async def _segments(db: AsyncSession, meeting_id: str) -> List[MeetingTranscriptSegment]:
    return list((await db.execute(select(MeetingTranscriptSegment).where(MeetingTranscriptSegment.meeting_id == meeting_id)
                                  .order_by(MeetingTranscriptSegment.idx))).scalars().all())


async def _items(db: AsyncSession, meeting_id: str) -> List[MeetingReviewItem]:
    return list((await db.execute(select(MeetingReviewItem).where(MeetingReviewItem.meeting_id == meeting_id)
                                  .order_by(MeetingReviewItem.start_sec, MeetingReviewItem.created_at))).scalars().all())


def _minutes_of(m: Meeting) -> dict:
    try:
        return json.loads(m.minutes_json or "{}") or {}
    except ValueError:
        return {}


def _segment_dict(s: MeetingTranscriptSegment, names: dict) -> dict:
    return {
        "id": s.id, "idx": s.idx, "start_sec": s.start_sec, "end_sec": s.end_sec,
        "ts_label": pipeline.fmt_ts(s.start_sec), "speaker_id": s.speaker_id, "speaker_label": s.speaker_label,
        "speaker_name": names.get(s.speaker_id) if s.speaker_id else None, "identified": bool(s.identified),
        "low_confidence": bool(s.low_confidence), "source_language": s.source_language or "en", "text": s.text,
        "edited": bool(s.edited_at), "original_text": s.original_text if s.edited_at else None,
        "edited_by_name": names.get(s.edited_by) if s.edited_by else None,
    }


def _meeting_dict(m: Meeting, names: dict) -> dict:
    return {
        "id": m.id, "title": m.title, "meeting_date": m.meeting_date.isoformat() if m.meeting_date else None,
        "status": m.status, "source": m.source, "language": m.language, "asr_model": m.asr_model,
        "duration_sec": m.duration_sec, "host_id": m.host_id, "host_name": names.get(m.host_id, "Unknown"),
        "department": m.department, "minutes_source": m.minutes_source,
        "finalized_at": m.finalized_at.isoformat() if m.finalized_at else None,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


async def _sync_action_items(db: AsyncSession, m: Meeting) -> None:
    items = await _items(db, m.id)
    minutes = _minutes_of(m)
    minutes["action_items"] = minutes_svc.action_items_from_items(items, await _names(db))
    m.minutes_json = json.dumps(minutes)
    pipeline.refresh_search_text(m, await _segments(db, m.id), minutes)


async def _detail(db: AsyncSession, actor: User, m: Meeting) -> dict:
    names = await _names(db)
    items = await _items(db, m.id)
    visible = [i for i in items if access.can_see_item(actor, m, i)]
    counts = {k: sum(1 for i in visible if i.status == k) for k in ("proposed", "accepted", "rejected", "merged")}
    manage = access.can_manage_meeting(actor, m)
    payload = {
        "meeting": _meeting_dict(m, names),
        "minutes": _minutes_of(m),
        "segments": [_segment_dict(s, names) for s in await _segments(db, m.id)],
        "review_items": [review_svc.item_to_dict(i, names) for i in visible],
        "counts": counts,
        "permissions": {
            "can_manage": manage,
            "can_decide_own": actor.role == R.employee,
            "read_only": actor.role in (R.auditor, R.admin) and not manage,
            "can_export": True,
            "is_finalized": m.status == "finalized",
        },
    }
    return minimise(payload, actor)


# ── Options ───────────────────────────────────────────────────────────────────

@router.get("/options")
async def meeting_options(db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    """ASR options for the upload form + whether this user can host."""
    admin = await settings_store.refresh_runtime(db)
    status = whisper_service.asr_status()
    return {
        "can_host": can_host_meeting(actor),
        "languages": [{"code": "auto", "label": "Auto-detect (EN / HI / GU)"}, {"code": "en", "label": "English"},
                      {"code": "hi", "label": "Hindi → English"}, {"code": "gu", "label": "Gujarati → English"}],
        "models": [{"size": m["size"], "installed": m["installed"], "allowed": m["allowed"]} for m in status["models"]],
        "default_model": admin["asr_model"] or status["config_default"],
        "max_upload_mb": int(_cfg().get("max_upload_mb", get_config().get("app", {}).get("upload_size_limit_mb", 50))),
        "max_audio_seconds": int(_cfg().get("max_audio_seconds", 3600)),
        "audio_types": list(AUDIO_EXTS),
    }


@router.get("/people")
async def meeting_people(db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    """Users the caller may filter by (scope_users)."""
    rows = (await db.execute(scope_users(select(User).where(User.is_active == True), actor)  # noqa: E712
                             .order_by(User.full_name))).scalars().all()
    return [{"id": u.id, "full_name": u.full_name, "department": u.department, "role": u.role.value}
            for u in rows if u.role != R.auditor]


# ── Search / history ──────────────────────────────────────────────────────────

@router.get("")
async def search_meetings(
    q: Optional[str] = Query(None, max_length=200),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    speaker_id: Optional[str] = Query(None, max_length=36),
    status: Optional[str] = Query(None, pattern="^(in_review|finalized)$"),
    page: int = Query(1, ge=1, le=10000),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(ALL_ROLES),
):
    """Full-text search over title + transcript + minutes, with date / speaker / status filters and paging."""
    stmt = access.scope_meetings(select(Meeting), actor)
    terms = [t for t in re.findall(r"[\w'-]+", (q or "").lower(), flags=re.UNICODE) if len(t) >= 2][:8]
    for t in terms:
        stmt = stmt.where(Meeting.search_text.like(f"%{_like_escape(t)}%", escape="\\"))
    df = _parse_dt(date_from)
    dt = _parse_dt(date_to)
    if df:
        stmt = stmt.where(Meeting.meeting_date >= df)
    if dt:
        if date_to and len(date_to) <= 10:
            dt = dt + timedelta(days=1)
        stmt = stmt.where(Meeting.meeting_date < dt)
    if speaker_id:
        stmt = stmt.where(Meeting.participant_ids.like(access.participant_token(_like_escape(speaker_id)), escape="\\"))
    if status:
        stmt = stmt.where(Meeting.status == status)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = (await db.execute(stmt.order_by(Meeting.meeting_date.desc(), Meeting.created_at.desc())
                             .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    names = await _names(db)
    ids = [m.id for m in rows]
    counts: dict = {}
    if ids:
        item_rows = (await db.execute(select(MeetingReviewItem.meeting_id, MeetingReviewItem.status,
                                             MeetingReviewItem.owner_id).where(MeetingReviewItem.meeting_id.in_(ids)))).all()
        for mid, st, owner in item_rows:
            if actor.role == R.employee and owner != actor.id:
                continue
            c = counts.setdefault(mid, {"proposed": 0, "accepted": 0, "rejected": 0, "merged": 0})
            c[st] = c.get(st, 0) + 1
    items = []
    for m in rows:
        d = _meeting_dict(m, names)
        d["snippet"] = _snippet(m.transcript_text or "", terms) if terms else (m.transcript_text or "")[:180]
        d["counts"] = counts.get(m.id, {"proposed": 0, "accepted": 0, "rejected": 0, "merged": 0})
        d["participants"] = [names.get(x) for x in (m.participant_ids or "").strip(",").split(",") if x and names.get(x)]
        items.append(d)
    return {"items": items, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size), "query_terms": terms}


# ── Create (hosts only) ──────────────────────────────────────────────────────

class TranscriptLine(BaseModel):
    speaker: str = Field("Speaker", max_length=128)
    text: str = Field(..., max_length=4000)
    speaker_id: Optional[str] = Field(None, max_length=36)
    start_sec: Optional[float] = Field(None, ge=0, le=86400)
    end_sec: Optional[float] = Field(None, ge=0, le=86400)


class MeetingCreate(BaseModel):
    title: str = Field("Team meeting", max_length=200)
    meeting_date: Optional[str] = None
    transcript: Optional[str] = Field(None, max_length=200_000)
    lines: Optional[List[TranscriptLine]] = Field(None, max_length=2000)


_LINE_RE = re.compile(r"^\s*(?:\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\]\s*)?([^:\n]{1,64}?)\s*:\s*(.+)$")


def parse_transcript_text(raw: str) -> List[dict]:
    """'[mm:ss] Name: text' or 'Name: text' lines; continuation lines join the previous turn."""
    out: List[dict] = []
    for line in (raw or "").splitlines():
        if not line.strip():
            continue
        m = _LINE_RE.match(line)
        if m and not m.group(4).strip().lower().startswith(("http", "https")):
            ts = None
            if m.group(3) is not None:
                ts = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            out.append({"speaker": m.group(4).strip(), "text": m.group(5).strip(), "start_sec": ts})
        elif out:
            out[-1]["text"] += " " + line.strip()
        else:
            out.append({"speaker": "Speaker", "text": line.strip(), "start_sec": None})
    return out


async def _resolve_lines(db: AsyncSession, actor: User, lines: List[dict]) -> List[dict]:
    users = list((await db.execute(scope_users(select(User).where(User.is_active == True), actor))).scalars().all())  # noqa: E712
    users = [u for u in users if u.role != R.auditor]
    segs: List[dict] = []
    clock = 0.0
    for ln in lines:
        text = " ".join(str(ln.get("text") or "").split())
        if not text:
            continue
        spk_id, label = None, (ln.get("speaker") or "Speaker").strip()[:128] or "Speaker"
        if ln.get("speaker_id"):
            target = await db.get(User, ln["speaker_id"])
            if target is None or not can_view_user(actor, target):
                raise HTTPException(status_code=404, detail="User not found")
            spk_id, label = target.id, target.full_name
        else:
            matched = match_user_by_spoken_name(label, users) if label.lower() not in ("speaker", "unknown") else None
            if matched is not None:
                spk_id = matched.id
        start = ln.get("start_sec")
        start = float(start) if start is not None else clock
        dur = max(2.0, len(text.split()) / 2.5)  # ≈150 wpm when no timestamps are given
        end = float(ln.get("end_sec")) if ln.get("end_sec") is not None else start + dur
        clock = max(clock, end)
        segs.append({"start_sec": round(start, 2), "end_sec": round(end, 2), "speaker_id": spk_id, "speaker_label": label,
                     "identified": False, "low_confidence": False, "source_language": "en", "text": text})
    return segs


@router.post("", status_code=201)
async def create_meeting_from_text(body: MeetingCreate, request: Request, db: AsyncSession = Depends(get_db),
                                   actor: User = Depends(ALL_ROLES)):
    """Create a meeting from a pasted / typed transcript (no audio). Hosts only."""
    _require_host(actor)
    lines = [ln.model_dump() for ln in body.lines] if body.lines else parse_transcript_text(body.transcript or "")
    segs = await _resolve_lines(db, actor, lines)
    if not segs:
        raise HTTPException(status_code=422, detail="The transcript is empty.")
    m = await pipeline.create_meeting(db, actor, body.title, segs, source="text",
                                      meeting_date=_parse_dt(body.meeting_date), language="en", request=request)
    await db.commit()
    return await _detail(db, actor, m)


@router.post("/upload", status_code=201)
async def upload_meeting_audio(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form("Team meeting", max_length=200),
    language: str = Form("auto"),
    asr_model: str = Form(""),
    meeting_date: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(ALL_ROLES),
):
    """
    Upload a meeting recording → VAD + ECAPA diarization + Faster-Whisper (EN/HI/GU → English) with the
    admin model (or this request's `asr_model` override), auto language detection (or `language` override)
    and the custom vocabulary → review proposals + minutes. The audio is processed in memory and discarded.
    """
    _require_host(actor)
    ratelimit.enforce(request, "meeting_transcribe", subject=actor.id)
    if language not in LANGS:
        raise HTTPException(status_code=422, detail="language must be auto, en, hi or gu")
    if asr_model and asr_model not in whisper_service.allowed_models():
        raise HTTPException(status_code=422, detail="asr_model must be one of " + ", ".join(whisper_service.allowed_models()))
    ext = os.path.splitext(sanitize_display_name(file.filename or ""))[1].lower()
    if ext not in AUDIO_EXTS:
        raise HTTPException(status_code=415, detail=f"File type {ext or '(none)'} is not allowed.")
    max_mb = int(_cfg().get("max_upload_mb", get_config().get("app", {}).get("upload_size_limit_mb", 50)))
    data = await file.read(max_mb * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(status_code=422, detail="Empty file.")
    check_audio_bytes(data, ext, max_mb)

    from app.core.audio.preprocess import process_audio_bytes
    from app.core.embedding.template_manager import load_enrolled_templates
    from app.core.live.diarization import diarize_audio

    try:
        prep = await asyncio.to_thread(process_audio_bytes, data, f"meeting{ext}", 1.0)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)[:200])
    finally:
        del data
    duration = round(len(prep.raw_audio) / float(prep.sample_rate), 2)
    if duration > float(_cfg().get("max_audio_seconds", 3600)):
        raise HTTPException(status_code=413, detail="Recording is longer than the allowed duration.")
    if "SILENCE_ONLY" in prep.quality.reason_codes:
        raise HTTPException(status_code=422, detail="Meeting recording appears silent.")
    templates = await load_enrolled_templates(db)
    ctx = await settings_store.asr_request_context(db, model_override=asr_model or None, include_vocab=True)
    hint = None if language == "auto" else language

    def _run():
        with ctx:
            used = whisper_service.resolve_model_choice(asr_model or None)
            return diarize_audio(prep.clean_audio, sr=prep.sample_rate, templates=templates, language_hint=hint), used

    diarized, model_used = await asyncio.to_thread(_run)
    segs = pipeline.segments_from_diarized(diarized)
    del prep
    if not segs:
        raise HTTPException(status_code=422, detail="No intelligible speech was found in the recording.")
    m = await pipeline.create_meeting(db, actor, title, segs, source="upload", meeting_date=_parse_dt(meeting_date),
                                      language=pipeline.dominant_language(segs), asr_model=model_used,
                                      duration_sec=duration, request=request)
    await db.commit()
    out = await _detail(db, actor, m)
    out["asr"] = {"model_used": model_used, "requested_model": asr_model or None, "language_requested": language}
    return out


# ── Detail / edits ────────────────────────────────────────────────────────────

@router.get("/{meeting_id}")
async def get_meeting(meeting_id: str, db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    return await _detail(db, actor, m)


class MeetingPatch(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    meeting_date: Optional[str] = None


@router.patch("/{meeting_id}")
async def update_meeting(meeting_id: str, body: MeetingPatch, request: Request, db: AsyncSession = Depends(get_db),
                         actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    access.require_manage_meeting(actor, m)
    if body.title is not None:
        m.title = " ".join(body.title.split())[:200]
    if body.meeting_date is not None:
        m.meeting_date = _parse_dt(body.meeting_date) or m.meeting_date
    pipeline.refresh_search_text(m, await _segments(db, m.id), _minutes_of(m))
    await write_audit(db, "meeting_updated", actor_id=actor.id, target_id=m.id, request=request,
                      details={"fields": [k for k, v in body.model_dump().items() if v is not None]})
    await db.commit()
    return await _detail(db, actor, m)


class SegmentPatch(BaseModel):
    text: Optional[str] = Field(None, max_length=4000)
    speaker_id: Optional[str] = Field(None, max_length=36)
    speaker_label: Optional[str] = Field(None, max_length=128)


@router.patch("/{meeting_id}/segments/{segment_id}")
async def edit_segment(meeting_id: str, segment_id: str, body: SegmentPatch, request: Request,
                       db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    """Edit one transcript turn (text and/or speaker). Keeps the machine text in original_text."""
    m = await access.load_meeting(db, actor, meeting_id)
    access.require_manage_meeting(actor, m)
    if m.status == "finalized":
        raise HTTPException(status_code=409, detail="The meeting is finalized.")
    seg = await db.get(MeetingTranscriptSegment, segment_id)
    if seg is None or seg.meeting_id != m.id:
        raise HTTPException(status_code=404, detail="Segment not found")
    fields = []
    if body.text is not None:
        txt = " ".join(body.text.split())
        if not txt:
            raise HTTPException(status_code=422, detail="Text cannot be empty")
        if seg.original_text is None:
            seg.original_text = seg.text
        seg.text = txt
        fields.append("text")
    if body.speaker_id is not None:
        if body.speaker_id == "":
            seg.speaker_id, seg.identified = None, False
            seg.speaker_label = (body.speaker_label or "Unknown Speaker")[:128]
        else:
            target = await db.get(User, body.speaker_id)
            if target is None or not can_view_user(actor, target):
                raise HTTPException(status_code=404, detail="User not found")
            seg.speaker_id, seg.speaker_label, seg.identified = target.id, target.full_name, False
            if f",{target.id}," not in (m.participant_ids or ""):
                m.participant_ids = (m.participant_ids or ",").rstrip(",") + f",{target.id},"
        fields.append("speaker")
    elif body.speaker_label is not None:
        seg.speaker_label = body.speaker_label.strip()[:128] or seg.speaker_label
        fields.append("speaker_label")
    if fields:
        seg.edited_by, seg.edited_at = actor.id, utcnow()
        pipeline.refresh_search_text(m, await _segments(db, m.id), _minutes_of(m))
        await write_audit(db, "meeting_transcript_edited", actor_id=actor.id, target_id=m.id, request=request,
                          details={"segment": seg.id, "fields": fields})
        await db.commit()
    return _segment_dict(seg, await _names(db))


@router.post("/{meeting_id}/review/re-extract")
async def re_extract(meeting_id: str, request: Request, db: AsyncSession = Depends(get_db),
                     actor: User = Depends(ALL_ROLES)):
    """Re-run extraction on the (edited) transcript. Decided items are kept; open proposals are replaced."""
    m = await access.load_meeting(db, actor, meeting_id)
    access.require_manage_meeting(actor, m)
    if m.status == "finalized":
        raise HTTPException(status_code=409, detail="The meeting is finalized.")
    old = [i for i in await _items(db, m.id) if i.status == "proposed"]
    for i in old:
        await db.delete(i)
    await db.flush()
    segs = await _segments(db, m.id)
    decided = {(i.title.lower(), i.owner_id) for i in await _items(db, m.id)}
    new_items = [i for i in await pipeline.generate_items(db, actor, m, segs)]
    for i in new_items:
        if (i.title.lower(), i.owner_id) in decided:
            await db.delete(i)
    await db.flush()
    items = await _items(db, m.id)
    m.participant_ids = pipeline.compute_participants(segs, items, m.host_id)
    await pipeline.rebuild_minutes(db, m, segs, items)
    await write_audit(db, "meeting_review_reextracted", actor_id=actor.id, target_id=m.id, request=request,
                      details={"replaced": len(old), "proposals": sum(1 for i in items if i.status == "proposed")})
    await db.commit()
    return await _detail(db, actor, m)


# ── Review panel ──────────────────────────────────────────────────────────────

@router.get("/{meeting_id}/review")
async def list_review_items(meeting_id: str, db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    names = await _names(db)
    return [review_svc.item_to_dict(i, names) for i in await _items(db, m.id) if access.can_see_item(actor, m, i)]


@router.get("/{meeting_id}/assignable")
async def assignable(meeting_id: str, db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    if not access.can_manage_meeting(actor, m):
        return []
    return [{"id": u.id, "full_name": u.full_name, "department": u.department, "role": u.role.value}
            for u in await pipeline.assignable_users(db, actor)]


async def _load_item(db: AsyncSession, actor: User, m: Meeting, item_id: str) -> MeetingReviewItem:
    item = await db.get(MeetingReviewItem, item_id)
    if item is None or item.meeting_id != m.id or not access.can_see_item(actor, m, item):
        raise HTTPException(status_code=404, detail="Review item not found")
    return item


class ItemPatch(BaseModel):
    title: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = Field(None, max_length=4000)
    owner_id: Optional[str] = Field(None, max_length=36)
    priority: Optional[str] = None
    due_date: Optional[str] = Field(None, max_length=10)
    project: Optional[str] = Field(None, max_length=128)
    item_status: Optional[str] = None


@router.patch("/{meeting_id}/review/{item_id}")
async def edit_review_item(meeting_id: str, item_id: str, body: ItemPatch, request: Request,
                           db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    item = await _load_item(db, actor, m, item_id)
    access.require_decide_item(actor, m, item)
    changes = body.model_dump(exclude_unset=True)
    changed = await review_svc.edit_item(db, actor, m, item, changes, _dup_threshold())
    if changed:
        await _sync_action_items(db, m)
        await write_audit(db, "meeting_review_edited", actor_id=actor.id, target_id=item.id, request=request,
                          details={"meeting": m.id, "fields": changed})
        await db.commit()
    return review_svc.item_to_dict(item, await _names(db))


class AcceptBody(BaseModel):
    confirm_delegation: bool = False
    as_draft: bool = False
    note: Optional[str] = Field(None, max_length=1000)


@router.post("/{meeting_id}/review/{item_id}/accept")
async def accept_review_item(meeting_id: str, item_id: str, body: AcceptBody, request: Request,
                             db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    """Accept → creates ONE Task via the existing task fields. Delegations need confirm_delegation=true."""
    m = await access.load_meeting(db, actor, meeting_id)
    item = await _load_item(db, actor, m, item_id)
    access.require_decide_item(actor, m, item)
    task = await review_svc.accept_item(db, actor, m, item, body.confirm_delegation, body.as_draft, body.note)
    await _sync_action_items(db, m)
    await write_audit(db, "meeting_review_accepted", actor_id=actor.id, target_id=item.id, request=request,
                      details={"meeting": m.id, "task": task.id, "kind": item.kind,
                               "delegation_confirmed": bool(item.requires_confirmation and body.confirm_delegation),
                               "workflow_state": task.workflow_state, "confidence": item.confidence_label})
    await db.commit()
    names = await _names(db)
    return {"item": review_svc.item_to_dict(item, names),
            "task": {"id": task.id, "title": task.title, "assignee_id": task.assignee_id,
                     "assignee_name": names.get(task.assignee_id), "priority": task.priority, "status": task.status,
                     "workflow_state": task.workflow_state, "issue_key": getattr(task, "issue_key", None),
                     "requires_manager_approval": bool(task.requires_manager_approval),
                     "manager_approved": bool(task.manager_approved),
                     "deadline": task.deadline.isoformat() if task.deadline else None}}


class RejectBody(BaseModel):
    note: Optional[str] = Field(None, max_length=1000)


@router.post("/{meeting_id}/review/{item_id}/reject")
async def reject_review_item(meeting_id: str, item_id: str, request: Request, body: Optional[RejectBody] = None,
                             db: AsyncSession = Depends(get_db), actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    item = await _load_item(db, actor, m, item_id)
    access.require_decide_item(actor, m, item)
    await review_svc.reject_item(actor, item, body.note if body else None)
    await _sync_action_items(db, m)
    await write_audit(db, "meeting_review_rejected", actor_id=actor.id, target_id=item.id, request=request,
                      details={"meeting": m.id, "kind": item.kind})
    await db.commit()
    return review_svc.item_to_dict(item, await _names(db))


@router.post("/{meeting_id}/review/{item_id}/reopen")
async def reopen_review_item(meeting_id: str, item_id: str, request: Request, db: AsyncSession = Depends(get_db),
                             actor: User = Depends(ALL_ROLES)):
    """Undo a rejection (used by the Undo toast)."""
    m = await access.load_meeting(db, actor, meeting_id)
    item = await _load_item(db, actor, m, item_id)
    access.require_decide_item(actor, m, item)
    await review_svc.reopen_item(actor, item)
    await _sync_action_items(db, m)
    await write_audit(db, "meeting_review_reopened", actor_id=actor.id, target_id=item.id, request=request,
                      details={"meeting": m.id})
    await db.commit()
    return review_svc.item_to_dict(item, await _names(db))


class MergeBody(BaseModel):
    primary_id: str = Field(..., max_length=36)
    secondary_id: str = Field(..., max_length=36)
    title: Optional[str] = Field(None, max_length=255)


@router.post("/{meeting_id}/review/merge")
async def merge_review_items(meeting_id: str, body: MergeBody, request: Request, db: AsyncSession = Depends(get_db),
                             actor: User = Depends(ALL_ROLES)):
    """Merge two open proposals into one (host / supervisor in scope)."""
    m = await access.load_meeting(db, actor, meeting_id)
    access.require_manage_meeting(actor, m)
    a = await _load_item(db, actor, m, body.primary_id)
    b = await _load_item(db, actor, m, body.secondary_id)
    merged = await review_svc.merge_items(db, actor, m, a, b, body.title, _dup_threshold())
    await _sync_action_items(db, m)
    await write_audit(db, "meeting_review_merged", actor_id=actor.id, target_id=merged.id, request=request,
                      details={"meeting": m.id, "merged": b.id})
    await db.commit()
    names = await _names(db)
    return {"item": review_svc.item_to_dict(merged, names), "merged": review_svc.item_to_dict(b, names)}


# ── Minutes / finalize ────────────────────────────────────────────────────────

@router.post("/{meeting_id}/minutes/regenerate")
async def regenerate_minutes(meeting_id: str, request: Request, db: AsyncSession = Depends(get_db),
                             actor: User = Depends(ALL_ROLES)):
    """Rebuild minutes (rule-based; polished by the local LLM only when that feature flag is on)."""
    m = await access.load_meeting(db, actor, meeting_id)
    access.require_manage_meeting(actor, m)
    minutes = await pipeline.rebuild_minutes(db, m, await _segments(db, m.id), await _items(db, m.id))
    await write_audit(db, "meeting_minutes_regenerated", actor_id=actor.id, target_id=m.id, request=request,
                      details={"source": m.minutes_source})
    await db.commit()
    return {"minutes": minutes, "minutes_source": m.minutes_source}


class MinutesPut(BaseModel):
    summary: Optional[str] = Field(None, max_length=4000)
    decisions: Optional[List[str]] = Field(None, max_length=100)
    blockers: Optional[List[str]] = Field(None, max_length=100)
    risks: Optional[List[str]] = Field(None, max_length=100)


@router.put("/{meeting_id}/minutes")
async def edit_minutes(meeting_id: str, body: MinutesPut, request: Request, db: AsyncSession = Depends(get_db),
                       actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    access.require_manage_meeting(actor, m)
    minutes = _minutes_of(m)
    if body.summary is not None:
        minutes["summary"] = " ".join(body.summary.split())
    for key in ("decisions", "blockers", "risks"):
        vals = getattr(body, key)
        if vals is not None:
            minutes[key] = [{"text": " ".join(v.split())[:600], "speaker": None, "start_sec": None}
                            for v in vals if v and v.strip()]
    m.minutes_json = json.dumps(minutes)
    m.minutes_source = "edited"
    pipeline.refresh_search_text(m, await _segments(db, m.id), minutes)
    await write_audit(db, "meeting_minutes_edited", actor_id=actor.id, target_id=m.id, request=request,
                      details={"fields": [k for k, v in body.model_dump().items() if v is not None]})
    await db.commit()
    return {"minutes": minutes, "minutes_source": m.minutes_source}


@router.post("/{meeting_id}/finalize")
async def finalize_meeting(meeting_id: str, request: Request, db: AsyncSession = Depends(get_db),
                           actor: User = Depends(ALL_ROLES)):
    m = await access.load_meeting(db, actor, meeting_id)
    access.require_manage_meeting(actor, m)
    await _sync_action_items(db, m)
    m.status, m.finalized_at, m.finalized_by = "finalized", utcnow(), actor.id
    pending = sum(1 for i in await _items(db, m.id) if i.status == "proposed")
    await write_audit(db, "meeting_finalized", actor_id=actor.id, target_id=m.id, request=request,
                      details={"open_proposals": pending})
    await db.commit()
    return await _detail(db, actor, m)


# ── Export (step-up) ──────────────────────────────────────────────────────────

@router.get("/{meeting_id}/export")
async def export_meeting(meeting_id: str, request: Request, format: str = Query("pdf", pattern="^(pdf|xlsx)$"),
                         db: AsyncSession = Depends(get_db), actor: User = Depends(require_step_up())):
    """PDF (print-safe, Royal Violet header) or Excel export of one meeting. Requires step-up."""
    if actor.role not in (R.employee, R.sub_manager, R.manager, R.admin, R.auditor):  # pragma: no cover
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    ratelimit.enforce(request, "export", subject=actor.id)
    m = await access.load_meeting(db, actor, meeting_id)
    names = await _names(db)
    segs = await _segments(db, m.id)
    minutes = _minutes_of(m)
    items = [i for i in await _items(db, m.id) if access.can_see_item(actor, m, i)]
    if actor.role == R.employee and m.host_id != actor.id:
        minutes = dict(minutes)
        minutes["action_items"] = [a for a in minutes.get("action_items") or []
                                   if a.get("item_id") in {i.id for i in items}]
    host = names.get(m.host_id, "Unknown")
    if format == "pdf":
        content, media = export_svc.build_pdf(m, segs, minutes, host), "application/pdf"
    else:
        content = export_svc.build_xlsx(m, segs, minutes, [review_svc.item_to_dict(i, names) for i in items], host)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    fname = export_svc.export_filename(m, format)
    await write_audit(db, "meeting_exported", actor_id=actor.id, target_id=m.id, request=request,
                      details={"format": format, "bytes": len(content)})
    await db.commit()
    return Response(content=content, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{fname}"', "X-Content-Type-Options": "nosniff"})

