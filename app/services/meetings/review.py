"""
Review decisions. Only ACCEPTED items create Tasks, and they are created with exactly the fields the
existing POST /tasks path uses (workflow_state Draft/Sent, sub-manager High-priority → manager approval,
broadcast_at, notification, estimated hours …) so Kanban, approvals, Teams links and exports keep working.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timezone
from typing import List, Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.auth import utcnow
from app.db.models import RoleEnum, Task, User
from app.db.models_meetings import Meeting, MeetingReviewItem
from app.services.meetings.access import can_assign_to, can_manage_meeting
from app.services.meetings.proposals import confidence_label, task_ref_label
from app.services.notifications import push_notification
from app.services.work_summarizer import find_possible_duplicates

PRIORITIES = ("High", "Medium", "Low")
ITEM_STATUSES = ("Pending", "In Progress", "Completed")
_PRIO_RANK = {"High": 3, "Medium": 2, "Low": 1}


def reasons_of(item: MeetingReviewItem) -> List[str]:
    try:
        v = json.loads(item.confidence_reasons or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except ValueError:
        return []


def add_reason(item: MeetingReviewItem, reason: str) -> None:
    r = reasons_of(item)
    if reason not in r:
        r.append(reason)
    item.confidence_reasons = json.dumps(r[-20:])


def item_to_dict(item: MeetingReviewItem, names: dict) -> dict:
    try:
        seg_ids = json.loads(item.source_segment_ids or "[]")
    except ValueError:
        seg_ids = []
    return {
        "id": item.id, "meeting_id": item.meeting_id, "kind": item.kind, "status": item.status,
        "title": item.title, "description": item.description or "", "item_status": item.item_status,
        "owner_id": item.owner_id, "owner_name": names.get(item.owner_id) if item.owner_id else None,
        "owner_spoken": item.owner_spoken, "speaker_id": item.speaker_id, "speaker_label": item.speaker_label,
        "requires_confirmation": bool(item.requires_confirmation), "priority": item.priority,
        "due_date": item.due_date.isoformat() if item.due_date else None, "due_phrase": item.due_phrase,
        "project": item.project, "complexity": item.complexity, "estimated_minutes": item.estimated_minutes,
        "confidence": round(float(item.confidence or 0), 3), "confidence_label": item.confidence_label,
        "confidence_reasons": reasons_of(item), "source_segment_ids": seg_ids, "source_text": item.source_text or "",
        "start_sec": item.start_sec, "duplicate_of_task_id": item.duplicate_of_task_id,
        "duplicate_of_label": item.duplicate_of_label, "duplicate_score": item.duplicate_score,
        "possible_duplicate": (f"possible duplicate of {item.duplicate_of_label}" if item.duplicate_of_label else None),
        "merged_into_id": item.merged_into_id, "created_task_id": item.created_task_id,
        "llm_suggested": bool(item.llm_suggested),
        "decided_by_name": names.get(item.decided_by) if item.decided_by else None,
        "decided_at": item.decided_at.isoformat() if item.decided_at else None,
        "decision_note": item.decision_note or "",
    }


def _require_open(item: MeetingReviewItem) -> None:
    if item.status != "proposed":
        raise HTTPException(status_code=409, detail=f"This item is already {item.status}.")


async def _owner(db: AsyncSession, actor: User, owner_id: Optional[str]) -> User:
    target = await db.get(User, owner_id) if owner_id else None
    if target is None or not can_assign_to(actor, target):
        raise HTTPException(status_code=404, detail="Owner not found")
    return target


async def refresh_duplicate(db: AsyncSession, actor: User, item: MeetingReviewItem, threshold: float) -> None:
    from app.services.meetings.pipeline import open_tasks_in_scope
    dups = find_possible_duplicates(item.title, await open_tasks_in_scope(db, actor), threshold=threshold, limit=1)
    if dups:
        item.duplicate_of_task_id, item.duplicate_score = dups[0][0].id, round(dups[0][1], 3)
        item.duplicate_of_label = task_ref_label(dups[0][0])
    else:
        item.duplicate_of_task_id = item.duplicate_of_label = None
        item.duplicate_score = None


async def edit_item(db: AsyncSession, actor: User, meeting: Meeting, item: MeetingReviewItem, changes: dict,
                    dup_threshold: float) -> List[str]:
    _require_open(item)
    changed: List[str] = []
    supervisor = can_manage_meeting(actor, meeting)
    if "owner_id" in changes and changes["owner_id"] != item.owner_id:
        if not supervisor:
            raise HTTPException(status_code=403, detail="Only the host or a supervisor can change the owner")
        target = await _owner(db, actor, changes["owner_id"])
        item.owner_id = target.id
        delegation = item.item_status != "Completed" and (item.speaker_id is None or target.id != item.speaker_id)
        item.kind = "delegation" if delegation else "task"
        item.requires_confirmation = delegation
        add_reason(item, f"Owner set to {target.full_name} by reviewer")
        meeting.participant_ids = (meeting.participant_ids or ",")
        if f",{target.id}," not in meeting.participant_ids:
            meeting.participant_ids = meeting.participant_ids.rstrip(",") + f",{target.id},"
        changed.append("owner")
    if changes.get("title") is not None:
        title = " ".join(str(changes["title"]).split())[:255]
        if len(title) < 3:
            raise HTTPException(status_code=422, detail="Title is too short")
        if title != item.title:
            item.title = title
            await refresh_duplicate(db, actor, item, dup_threshold)
            changed.append("title")
    if changes.get("description") is not None:
        item.description = str(changes["description"])[:4000]
        changed.append("description")
    if changes.get("priority") is not None:
        if changes["priority"] not in PRIORITIES:
            raise HTTPException(status_code=422, detail="Invalid priority")
        item.priority = changes["priority"]
        changed.append("priority")
    if "due_date" in changes:
        raw = changes["due_date"]
        if raw in (None, ""):
            item.due_date = None
        else:
            try:
                item.due_date = date.fromisoformat(str(raw)[:10])
            except ValueError:
                raise HTTPException(status_code=422, detail="due_date must be YYYY-MM-DD")
        item.due_phrase = "set by reviewer"
        changed.append("due_date")
    if changes.get("project") is not None:
        item.project = str(changes["project"]).strip()[:128] or "Meeting"
        changed.append("project")
    if changes.get("item_status") is not None:
        if changes["item_status"] not in ITEM_STATUSES:
            raise HTTPException(status_code=422, detail="Invalid status")
        item.item_status = changes["item_status"]
        changed.append("item_status")
    if changed:
        item.updated_at = utcnow()
    return changed


def _deadline(d: Optional[date]) -> datetime:
    if d is None:
        return utcnow()
    return datetime.combine(d, time(19, 0), tzinfo=timezone.utc)


async def _maybe_assign_issue_key(db: AsyncSession, task: Task) -> None:
    """Give the task a workspace key (e.g. TM-13) when the Phase 3 default project already exists."""
    try:
        from app.db.models_workspace import WsProject
        from app.services.workspace.projects import assign_key
        proj = (await db.execute(select(WsProject).where(WsProject.is_default == True).limit(1))).scalar_one_or_none()  # noqa: E712
        if proj is not None:
            await assign_key(db, task, proj)
    except Exception:  # pragma: no cover - workspace not installed / mid-migration → backfill assigns later
        pass


async def create_task_for_item(db: AsyncSession, actor: User, meeting: Meeting, item: MeetingReviewItem,
                               assignee: User, as_draft: bool) -> Task:
    """Mirror of POST /tasks (app/api/tasks.py::create_task) for an accepted review item."""
    req_mgr_approval = bool(actor.role == RoleEnum.sub_manager and item.priority == "High")
    wf = "Draft" if as_draft else "Sent"
    now = utcnow()
    est_min = float(item.estimated_minutes or 60.0)
    desc = item.description or (f"From meeting “{meeting.title}” "
                                f"({meeting.meeting_date.date().isoformat() if meeting.meeting_date else ''}): "
                                f"{(item.source_text or '')[:600]}")
    t = Task(
        title=item.title.strip()[:255], description=desc, project=item.project or "Meeting",
        assignee_id=assignee.id, created_by=actor.id, priority=item.priority, status=item.item_status or "Pending",
        deadline=_deadline(item.due_date), notes=f"Accepted from meeting review ({item.confidence_label} confidence).",
        edited_by=actor.id, workflow_state=wf, checked=False, complexity=item.complexity or "Medium",
        estimated_hours=round(est_min / 60.0, 2), requires_manager_approval=req_mgr_approval,
        manager_approved=not req_mgr_approval, broadcast_at=None if as_draft else now,
        logged_minutes=est_min if item.item_status == "Completed" else 0.0,
    )
    db.add(t)
    await db.flush()
    await _maybe_assign_issue_key(db, t)
    if not as_draft and t.status != "Completed":
        await push_notification(db, assignee.id, f"New Task Assigned: {t.title[:40]}",
                                f"{actor.full_name} assigned you a {t.priority} priority task from the meeting "
                                f"“{meeting.title[:40]}”.", category="task_sent", link_section="tasks")
    return t


async def accept_item(db: AsyncSession, actor: User, meeting: Meeting, item: MeetingReviewItem,
                      confirm_delegation: bool, as_draft: bool, note: Optional[str] = None) -> Task:
    _require_open(item)
    if not item.owner_id:
        raise HTTPException(status_code=422, detail="Pick an owner before accepting this item.")
    if item.requires_confirmation and not confirm_delegation:
        raise HTTPException(status_code=409, detail="Delegation requires confirmation (confirm_delegation=true).")
    assignee = await _owner(db, actor, item.owner_id)
    if actor.role == RoleEnum.employee and assignee.id != actor.id:
        raise HTTPException(status_code=403, detail="Employees can only accept their own items")
    task = await create_task_for_item(db, actor, meeting, item, assignee, as_draft)
    item.status = "accepted"
    item.created_task_id = task.id
    item.decided_by = actor.id
    item.decided_at = utcnow()
    item.decision_note = (note or "")[:1000] or None
    return task


async def reject_item(actor: User, item: MeetingReviewItem, note: Optional[str]) -> None:
    _require_open(item)
    item.status = "rejected"
    item.decided_by = actor.id
    item.decided_at = utcnow()
    item.decision_note = (note or "")[:1000] or None


async def reopen_item(actor: User, item: MeetingReviewItem) -> None:
    if item.status != "rejected":
        raise HTTPException(status_code=409, detail="Only rejected items can be reopened.")
    item.status = "proposed"
    item.decided_by = None
    item.decided_at = None
    add_reason(item, "Reopened by reviewer")


async def merge_items(db: AsyncSession, actor: User, meeting: Meeting, primary: MeetingReviewItem,
                      secondary: MeetingReviewItem, title: Optional[str], dup_threshold: float) -> MeetingReviewItem:
    """Merge two open proposals into one: the primary survives (combined text, earliest due date,
    highest priority, max confidence); the secondary is marked `merged` and points at the primary."""
    if primary.id == secondary.id:
        raise HTTPException(status_code=422, detail="Pick two different items to merge.")
    _require_open(primary)
    _require_open(secondary)
    if title:
        primary.title = " ".join(title.split())[:255]
    if _PRIO_RANK.get(secondary.priority, 2) > _PRIO_RANK.get(primary.priority, 2):
        primary.priority = secondary.priority
    if secondary.due_date and (primary.due_date is None or secondary.due_date < primary.due_date):
        primary.due_date, primary.due_phrase = secondary.due_date, secondary.due_phrase
    if not primary.owner_id and secondary.owner_id:
        primary.owner_id, primary.owner_spoken = secondary.owner_id, secondary.owner_spoken
    if secondary.requires_confirmation or secondary.kind == "delegation":
        primary.kind, primary.requires_confirmation = "delegation", True
    texts = [t for t in (primary.source_text, secondary.source_text) if t]
    primary.source_text = " / ".join(dict.fromkeys(texts))[:1000]
    try:
        seg = list(dict.fromkeys(json.loads(primary.source_segment_ids or "[]") + json.loads(secondary.source_segment_ids or "[]")))
    except ValueError:
        seg = []
    primary.source_segment_ids = json.dumps(seg)
    primary.estimated_minutes = max(float(primary.estimated_minutes or 0), float(secondary.estimated_minutes or 0))
    primary.confidence = max(float(primary.confidence or 0), float(secondary.confidence or 0))
    primary.confidence_label = confidence_label(primary.confidence)
    add_reason(primary, f"Merged with “{secondary.title}”")
    await refresh_duplicate(db, actor, primary, dup_threshold)
    secondary.status = "merged"
    secondary.merged_into_id = primary.id
    secondary.decided_by = actor.id
    secondary.decided_at = utcnow()
    primary.updated_at = utcnow()
    return primary
