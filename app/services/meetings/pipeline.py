"""Persist a meeting: transcript segments → review proposals → minutes → search text."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security.audit import write_audit
from app.core.security.auth import utcnow
from app.core.security.scope import scope_tasks, scope_users
from app.db.models import RoleEnum, Task, User
from app.db.models_meetings import Meeting, MeetingReviewItem, MeetingTranscriptSegment
from app.services.meetings import minutes as minutes_svc
from app.services.meetings import ollama_client, settings_store
from app.services.meetings.access import can_assign_to
from app.services.meetings.proposals import build_proposals

MAX_SEGMENTS = 2000


def meetings_cfg() -> dict:
    return get_config().get("meetings", {}) or {}


def fmt_ts(sec) -> str:
    try:
        s = int(float(sec or 0))
    except (TypeError, ValueError):
        s = 0
    return f"{s // 60:02d}:{s % 60:02d}"


def transcript_lines(segments: Iterable) -> List[str]:
    out = []
    for s in segments:
        get = s.get if isinstance(s, dict) else (lambda k, _s=s: getattr(_s, k, None))
        out.append(f"[{fmt_ts(get('start_sec'))}] {get('speaker_label') or 'Speaker'}: {get('text') or ''}".strip())
    return out


async def assignable_users(db: AsyncSession, actor: User) -> List[User]:
    rows = (await db.execute(scope_users(select(User).where(User.is_active == True), actor))).scalars().all()  # noqa: E712
    return [u for u in rows if can_assign_to(actor, u)]


async def open_tasks_in_scope(db: AsyncSession, actor: User, limit: int = 2000) -> List[Task]:
    stmt = scope_tasks(select(Task).where(Task.status != "Completed"), actor).order_by(Task.created_at.desc()).limit(limit)
    return list((await db.execute(stmt)).scalars().all())


def item_to_row(meeting_id: str, p) -> MeetingReviewItem:
    return MeetingReviewItem(
        meeting_id=meeting_id, kind=p.kind, status="proposed", title=p.title[:255], description=None,
        item_status=p.item_status, owner_id=p.owner_id, owner_spoken=p.owner_spoken, speaker_id=p.speaker_id,
        speaker_label=p.speaker_label, requires_confirmation=p.requires_confirmation, priority=p.priority,
        due_date=p.due_date, due_phrase=p.due_phrase, project=(p.project or "Meeting")[:128],
        complexity=p.complexity, estimated_minutes=p.estimated_minutes, confidence=p.confidence,
        confidence_label=p.confidence_label, confidence_reasons=json.dumps(p.reasons),
        source_segment_ids=json.dumps(p.source_segment_ids), source_text=p.source_text, start_sec=p.start_sec,
        duplicate_of_task_id=p.duplicate_of_task_id, duplicate_of_label=p.duplicate_of_label,
        duplicate_score=p.duplicate_score,
    )


def compute_participants(segments: Iterable, items: Iterable, host_id: str) -> str:
    ids = []
    for s in segments:
        sid = s.get("speaker_id") if isinstance(s, dict) else getattr(s, "speaker_id", None)
        if sid and sid not in ids:
            ids.append(sid)
    for it in items:
        oid = getattr(it, "owner_id", None)
        if oid and oid not in ids:
            ids.append(oid)
    if host_id not in ids:
        ids.append(host_id)
    return "," + ",".join(ids) + ","


async def user_names(db: AsyncSession) -> dict:
    return {u.id: u.full_name for u in (await db.execute(select(User))).scalars().all()}


async def rebuild_minutes(db: AsyncSession, meeting: Meeting, segments: List, items: List[MeetingReviewItem],
                          use_llm: Optional[bool] = None) -> dict:
    names = await user_names(db)
    seg_dicts = [{"speaker_label": s.speaker_label, "text": s.text, "start_sec": s.start_sec} for s in segments]
    minutes = minutes_svc.build_rule_minutes(seg_dicts, items, names)
    source = "rule-based"
    if use_llm is None:
        use_llm = settings_store.llm_enabled_effective(await settings_store.get_admin_settings(db))
    if use_llm:
        live_items = [it for it in items if it.status == "proposed"]
        polish = ollama_client.polish_minutes(transcript_lines(segments), minutes, [it.title for it in live_items], True)
        if polish:
            minutes = minutes_svc.apply_llm_polish(minutes, polish)
            for t in polish["titles"]:
                it = live_items[t["index"]]
                if it.title != t["title"]:
                    it.title = t["title"][:255]
                    reasons = json.loads(it.confidence_reasons or "[]")
                    reasons.append("Title polished by the local LLM")
                    it.confidence_reasons = json.dumps(reasons)
                    it.llm_suggested = True
            minutes["action_items"] = minutes_svc.action_items_from_items(items, names)
            source = "ollama"
    meeting.minutes_json = json.dumps(minutes)
    meeting.minutes_source = source
    refresh_search_text(meeting, segments, minutes, names)
    return minutes


def refresh_search_text(meeting: Meeting, segments: List, minutes: dict, names: Optional[dict] = None) -> None:
    lines = transcript_lines(segments)
    meeting.transcript_text = "\n".join(lines)
    meeting.search_text = "\n".join([meeting.title or "", meeting.transcript_text, minutes_svc.minutes_to_text(minutes)]).lower()


async def create_meeting(db: AsyncSession, host: User, title: str, segments: List[dict], source: str,
                         meeting_date: Optional[datetime] = None, language: Optional[str] = None,
                         asr_model: Optional[str] = None, duration_sec: Optional[float] = None,
                         request=None, staged_tasks: Optional[List[Task]] = None) -> Meeting:
    """Create the meeting + segments + review proposals + minutes in the caller's transaction (no commit).

    staged_tasks: tasks the live meeting already created (Voice Host staging card). They are recorded as
    accepted review items linked to those tasks, and only speech NOT credited to a speaker
    (segment dict "credited" is False) becomes new proposals — so nothing is created twice.
    """
    when = meeting_date or utcnow()
    m = Meeting(title=(title or "Team meeting").strip()[:200] or "Team meeting", host_id=host.id,
                department=host.department, meeting_date=when, status="in_review", source=source,
                language=language, asr_model=asr_model, duration_sec=duration_sec)
    db.add(m)
    await db.flush()
    seg_rows: List[MeetingTranscriptSegment] = []
    for i, s in enumerate(segments[:MAX_SEGMENTS]):
        row = MeetingTranscriptSegment(
            meeting_id=m.id, idx=i, start_sec=s.get("start_sec"), end_sec=s.get("end_sec"),
            speaker_id=s.get("speaker_id"), speaker_label=(s.get("speaker_label") or "Speaker")[:128],
            identified=bool(s.get("identified")), low_confidence=bool(s.get("low_confidence")),
            source_language=(s.get("source_language") or "en")[:16], text=(s.get("text") or "").strip(),
            original_text=(s.get("text") or "").strip())
        db.add(row)
        seg_rows.append(row)
    await db.flush()
    if staged_tasks is None:
        items = await generate_items(db, host, m, seg_rows)
    else:
        items = staged_task_items(m.id, host, staged_tasks)
        for r in items:
            db.add(r)
        open_rows = [row for row, s in zip(seg_rows, segments[:MAX_SEGMENTS]) if not s.get("credited")]
        items += await generate_items(db, host, m, open_rows) if open_rows else []
    m.participant_ids = compute_participants(seg_rows, items, host.id)
    await rebuild_minutes(db, m, seg_rows, items)
    await write_audit(db, "meeting_created", actor_id=host.id, target_id=m.id, request=request,
                      details={"source": source, "segments": len(seg_rows), "proposals": len(items),
                               "asr_model": asr_model})
    return m


def staged_task_items(meeting_id: str, host: User, tasks: List[Task]) -> List[MeetingReviewItem]:
    """Accepted review items mirroring tasks the live meeting already staged/assigned."""
    now = utcnow()
    out, seen = [], set()
    for t in tasks:
        if t is None or t.id in seen:
            continue
        seen.add(t.id)
        est_min = float(getattr(t, "estimated_hours", 1.0) or 1.0) * 60.0
        state = getattr(t, "workflow_state", None) or "Sent"
        out.append(MeetingReviewItem(
            meeting_id=meeting_id, kind="task", status="accepted", title=(t.title or "Task")[:255],
            item_status=t.status or "Pending", owner_id=t.assignee_id, speaker_id=t.assignee_id,
            priority=t.priority if t.priority in ("High", "Medium", "Low") else "Medium",
            due_date=t.deadline.date() if t.deadline else None, project=(t.project or "Meeting")[:128],
            complexity=getattr(t, "complexity", None) or "Medium", estimated_minutes=est_min,
            confidence=1.0, confidence_label="High",
            confidence_reasons=json.dumps([
                "Created during the live meeting"
                + (" — approve & send it from the Voice Host staging card" if state == "Draft" else "")
            ]),
            source_segment_ids="[]", created_task_id=t.id, decided_by=host.id, decided_at=now,
        ))
    return out


async def generate_items(db: AsyncSession, actor: User, m: Meeting, seg_rows: List[MeetingTranscriptSegment]) -> List[MeetingReviewItem]:
    users = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())  # noqa: E712
    scoped = {u.id for u in users if can_assign_to(actor, u)}
    host = await db.get(User, m.host_id) if m.host_id != actor.id else actor
    if host is not None and host.role in (RoleEnum.manager, RoleEnum.sub_manager):
        scoped |= {u.id for u in users if can_assign_to(host, u)}
    open_tasks = await open_tasks_in_scope(db, actor)
    seg_dicts = [{"id": s.id, "speaker_id": s.speaker_id, "speaker_label": s.speaker_label, "text": s.text,
                  "start_sec": s.start_sec, "identified": s.identified, "low_confidence": s.low_confidence}
                 for s in seg_rows]
    props = build_proposals(seg_dicts, users, scoped, open_tasks, m.meeting_date,
                            dup_threshold=float(meetings_cfg().get("duplicate_threshold", 0.82)))
    rows = [item_to_row(m.id, p) for p in props]
    for r in rows:
        db.add(r)
    await db.flush()
    return rows


def segments_from_diarized(diarized) -> List[dict]:
    out = []
    for s in diarized:
        out.append({
            "start_sec": float(getattr(s, "start_sec", 0.0) or 0.0),
            "end_sec": float(getattr(s, "end_sec", 0.0) or 0.0),
            "speaker_id": getattr(s, "speaker_id", None) if getattr(s, "identified", False) else None,
            "speaker_label": getattr(s, "speaker_name", None) or "Speaker",
            "identified": bool(getattr(s, "identified", False)),
            # speech already credited to a person by the live meeting (voice match, spoken name, delegation)
            "credited": bool(getattr(s, "identified", False) or getattr(s, "credited", False)),
            "low_confidence": bool(getattr(s, "low_confidence", False) or getattr(s, "overlap_suspected", False)),
            "source_language": getattr(s, "source_language", "en") or "en",
            "text": (getattr(s, "english_text", "") or "").strip(),
        })
    return [s for s in out if s["text"]]


def dominant_language(segments: List[dict]) -> Optional[str]:
    counts: dict = {}
    for s in segments:
        lang = s.get("source_language") or "en"
        counts[lang] = counts.get(lang, 0) + len(s.get("text") or "")
    return max(counts, key=counts.get) if counts else None
