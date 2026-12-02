"""
app/services/workspace/issues.py — issue lifecycle: create, field edits, transitions, comments with
@mentions, links, watchers, clone, rank, delete (to an undo snapshot) and restore.

Permission checks that depend on the HTTP actor live in app/api/workspace.py; this module enforces
data rules (valid values, hierarchy, same-project sprint/parent) and always records activity and
emits events (automation + Teams).
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import DateTime, and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import scope
from app.core.security.auth import ensure_utc, utcnow
from app.db.models import RoleEnum, Task, User
from app.db.models_workspace import (
    WsActivity,
    WsAttachment,
    WsComment,
    WsDeletedIssue,
    WsIssueLink,
    WsProject,
    WsSprint,
    WsWatcher,
)
from app.services.notifications import push_notification
from app.services.workspace import activity, events, workflow
from app.services.workspace.access import issue_visibility, watcher_ids
from app.services.workspace.constants import (
    ISSUE_TYPES,
    PRIORITIES,
    canonical_priority,
    canonical_type,
    decode_labels,
    encode_labels,
)
from app.services.workspace.events import Chain, IssueEvent
from app.services.workspace.projects import RANK_STEP, apply_status, assign_key, get_workflow, renumber_ranks

MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_][A-Za-z0-9_.\-]{1,63})")
EDITABLE_FIELDS = ("title", "description", "priority", "issue_type", "labels", "components", "story_points",
                   "estimated_hours", "remaining_hours", "logged_minutes", "assignee_id", "sprint_id", "parent_id",
                   "deadline", "start_date")
_INVERSE_LINKS = {"is_blocked_by": "blocks", "is_duplicated_by": "duplicates"}
_ALLOWED_PARENT = {"Sub-task": ("Story", "Task", "Bug"), "Story": ("Epic",), "Task": ("Epic",), "Bug": ("Epic",),
                   "Epic": ()}


# ── Serialisation ──────────────────────────────────────────────────────────────

def remaining_hours(task: Task) -> float:
    if task.remaining_hours is not None:
        return round(max(0.0, float(task.remaining_hours)), 2)
    if task.ws_category == "done":
        return 0.0
    est = float(task.estimated_hours or 0.0)
    return round(max(0.0, est - float(task.logged_minutes or 0.0) / 60.0), 2)


def _iso(dt: datetime | None) -> str | None:
    return ensure_utc(dt).isoformat() if dt else None


def to_summary(task: Task, users: dict[str, User]) -> dict:
    a = users.get(task.assignee_id or "")
    r = users.get(task.created_by or "")
    return {
        "id": task.id, "key": task.issue_key, "project_id": task.ws_project_id, "title": task.title,
        "type": task.issue_type or "Task", "status": task.ws_status, "category": task.ws_category or "todo",
        "legacy_status": task.status, "workflow_state": task.workflow_state,
        "priority": task.priority or "Medium", "assignee_id": task.assignee_id,
        "assignee_name": a.full_name if a else None, "reporter_id": task.created_by,
        "reporter_name": r.full_name if r else None, "labels": decode_labels(task.labels),
        "components": decode_labels(task.components), "story_points": task.story_points,
        "estimate_hours": float(task.estimated_hours or 0.0), "logged_minutes": float(task.logged_minutes or 0.0),
        "remaining_hours": remaining_hours(task), "sprint_id": task.sprint_id, "parent_id": task.parent_id,
        "rank": task.backlog_rank, "due": _iso(task.deadline), "start": _iso(task.start_date),
        "created_at": _iso(task.created_at), "updated_at": _iso(task.updated_at), "resolved_at": _iso(task.resolved_at),
        "carry_forward_count": int(task.carry_forward_count or 0), "blocker_note": task.issue_note,
        "proof_of_work": task.proof_of_work, "task_code": getattr(task, "task_code", None),
    }


async def users_by_id(db: AsyncSession, ids: Iterable[str | None]) -> dict[str, User]:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    rows = (await db.execute(select(User).where(User.id.in_(wanted)))).scalars().all()
    return {u.id: u for u in rows}


async def summaries(db: AsyncSession, tasks: list[Task]) -> list[dict]:
    users = await users_by_id(db, [t.assignee_id for t in tasks] + [t.created_by for t in tasks])
    return [to_summary(t, users) for t in tasks]


# ── Validation helpers ─────────────────────────────────────────────────────────

def _parse_dt(value: Any, label: str) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return ensure_utc(value)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(422, f"Invalid {label} date.") from None
    return ensure_utc(dt)


async def _active_user(db: AsyncSession, user_id: str | None) -> User | None:
    if not user_id:
        return None
    user = await db.get(User, user_id)
    if user is None or not user.is_active or user.role == RoleEnum.auditor:
        raise HTTPException(404, "Assignee not found")
    return user


async def _validate_parent(db: AsyncSession, task_type: str, project_id: str, parent_id: str | None,
                           self_id: str | None = None) -> Task | None:
    if not parent_id:
        if task_type == "Sub-task":
            raise HTTPException(422, "A Sub-task needs a parent issue.")
        return None
    parent = await db.get(Task, parent_id)
    if parent is None or parent.ws_project_id != project_id or parent.id == self_id:
        raise HTTPException(422, "Parent issue must be another issue in the same project.")
    allowed = _ALLOWED_PARENT.get(task_type, ())
    if (parent.issue_type or "Task") not in allowed:
        raise HTTPException(422, f"A {task_type} cannot have a {parent.issue_type} as parent"
                                 f"{' (allowed: ' + ', '.join(allowed) + ')' if allowed else ''}.")
    return parent


async def _validate_sprint(db: AsyncSession, project_id: str, sprint_id: str | None) -> WsSprint | None:
    if not sprint_id:
        return None
    sprint = await db.get(WsSprint, sprint_id)
    if sprint is None or sprint.project_id != project_id or sprint.state == "completed":
        raise HTTPException(422, "Sprint must be an open sprint of the same project.")
    return sprint


def _number(value: Any, label: str, lo: float = 0.0, hi: float = 10_000.0) -> float | None:
    if value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"{label} must be a number.") from None
    if not lo <= num <= hi:
        raise HTTPException(422, f"{label} must be between {lo:g} and {hi:g}.")
    return num


async def _notify(db: AsyncSession, user_id: str | None, title: str, message: str, skip: str | None = None) -> None:
    if user_id and user_id != skip:
        await push_notification(db, user_id, title[:200], message[:1000], category="workspace", link_section="workspace")


# ── Create ─────────────────────────────────────────────────────────────────────

async def create_issue(db: AsyncSession, actor: User, project: WsProject, data: dict,
                       chain: Chain | None = None) -> Task:
    """Create an issue in `project`. `data` keys: title, description, issue_type, priority, assignee_id,
    labels, components, story_points, estimate_hours, parent_id, sprint_id, due, start, status."""
    title = str(data.get("title") or "").strip()
    if not 2 <= len(title) <= 255:
        raise HTTPException(422, "Summary must be 2–255 characters.")
    issue_type = canonical_type(data.get("issue_type") or "Task")
    if not issue_type:
        raise HTTPException(422, f"issue_type must be one of {', '.join(ISSUE_TYPES)}.")
    priority = canonical_priority(data.get("priority") or "Medium")
    if not priority:
        raise HTTPException(422, f"priority must be one of {', '.join(PRIORITIES)}.")
    assignee = await _active_user(db, data.get("assignee_id"))
    await _validate_parent(db, issue_type, project.id, data.get("parent_id"))
    sprint = await _validate_sprint(db, project.id, data.get("sprint_id"))
    wf = await get_workflow(db, project.id)
    now = utcnow()
    task = Task(
        title=title, description=(data.get("description") or None), project=project.name,
        assignee_id=assignee.id if assignee else None, created_by=actor.id, edited_by=actor.id,
        priority=priority, status="Pending", deadline=_parse_dt(data.get("due"), "due"),
        workflow_state="Sent", broadcast_at=now, accepted=False, checked=False,
        estimated_hours=_number(data.get("estimate_hours"), "Estimate", 0, 2000) or 2.0,
        issue_type=issue_type, labels=encode_labels(data.get("labels")), components=encode_labels(data.get("components")),
        story_points=_number(data.get("story_points"), "Story points", 0, 1000),
        parent_id=data.get("parent_id") or None, sprint_id=sprint.id if sprint else None,
        start_date=_parse_dt(data.get("start"), "start"), created_at=now, updated_at=now,
    )
    db.add(task)
    await assign_key(db, task, project)
    target = wf.by_name(data.get("status")) if data.get("status") else None
    status = target or wf.initial()
    task.status = status.legacy_status
    apply_status(task, status, now)
    await db.flush()
    db.add(WsWatcher(task_id=task.id, user_id=actor.id))
    activity.record(db, task.id, actor.id, None, None, task.issue_key, kind="create",
                    meta={"to_cat": status.category, "status": status.name})
    if assignee and assignee.id != actor.id:
        await _notify(db, assignee.id, f"{task.issue_key} assigned to you", f"{actor.full_name} assigned you '{title[:80]}'.")
    chain = chain or Chain()
    await events.dispatch(db, IssueEvent("created", task, actor.id, chain=chain))
    if assignee:
        await events.dispatch(db, IssueEvent("assigned", task, actor.id, {"assignee_id": (None, assignee.id)}, chain=chain))
    return task


# ── Field edits ────────────────────────────────────────────────────────────────

async def update_fields(db: AsyncSession, task: Task, changes: dict, actor_id: str | None,
                        chain: Chain | None = None) -> dict:
    """Apply whitelisted field changes, log each one and emit events. Returns {field: (old, new)}."""
    unknown = set(changes) - set(EDITABLE_FIELDS)
    if unknown:
        raise HTTPException(422, f"Unknown or read-only fields: {', '.join(sorted(unknown))}")
    diff: dict[str, tuple] = {}

    def setv(name: str, new: Any, shown_old: Any = None, shown_new: Any = None) -> None:
        old = getattr(task, name)
        if old != new:
            setattr(task, name, new)
            diff[name] = (shown_old if shown_old is not None else old, shown_new if shown_new is not None else new)

    if "title" in changes:
        title = str(changes["title"] or "").strip()
        if not 2 <= len(title) <= 255:
            raise HTTPException(422, "Summary must be 2–255 characters.")
        setv("title", title)
    if "description" in changes:
        setv("description", (str(changes["description"]) if changes["description"] else None))
    if "priority" in changes:
        p = canonical_priority(changes["priority"])
        if not p:
            raise HTTPException(422, f"priority must be one of {', '.join(PRIORITIES)}.")
        setv("priority", p)
    if "issue_type" in changes:
        t = canonical_type(changes["issue_type"])
        if not t:
            raise HTTPException(422, f"issue_type must be one of {', '.join(ISSUE_TYPES)}.")
        await _validate_parent(db, t, task.ws_project_id, changes.get("parent_id", task.parent_id), task.id)
        setv("issue_type", t)
    if "parent_id" in changes:
        await _validate_parent(db, task.issue_type or "Task", task.ws_project_id, changes["parent_id"], task.id)
        setv("parent_id", changes["parent_id"] or None)
    for name in ("labels", "components"):
        if name in changes:
            enc = encode_labels(changes[name])
            setv(name, enc, decode_labels(getattr(task, name)), decode_labels(enc))
    for name, label, hi in (("story_points", "Story points", 1000), ("estimated_hours", "Estimate", 2000),
                            ("remaining_hours", "Remaining", 2000), ("logged_minutes", "Logged minutes", 200_000)):
        if name in changes:
            val = _number(changes[name], label, 0, hi)
            if name in ("estimated_hours", "logged_minutes") and val is None:
                val = 0.0
            setv(name, val)
    if "assignee_id" in changes:
        user = await _active_user(db, changes["assignee_id"])
        setv("assignee_id", user.id if user else None)
        if "assignee_id" in diff:
            task.accepted = False
    if "sprint_id" in changes:
        sprint = await _validate_sprint(db, task.ws_project_id, changes["sprint_id"])
        setv("sprint_id", sprint.id if sprint else None)
    for name, label in (("deadline", "due"), ("start_date", "start")):
        if name in changes:
            new = _parse_dt(changes[name], label)
            if ensure_utc(getattr(task, name)) != new:
                diff[name] = (getattr(task, name), new)
                setattr(task, name, new)
    if not diff:
        return diff
    task.updated_at = utcnow()
    task.edited_by = actor_id or task.edited_by
    for name, (old, new) in diff.items():
        activity.record(db, task.id, actor_id, name, old, new, meta={"source": "automation"} if chain and chain.depth else None)
    await db.flush()
    chain = chain or Chain()
    if "assignee_id" in diff:
        actor = await db.get(User, actor_id) if actor_id else None
        await _notify(db, task.assignee_id, f"{task.issue_key} assigned to you",
                      f"{actor.full_name if actor else 'Automation'} assigned you '{task.title[:80]}'.", skip=actor_id)
        await events.dispatch(db, IssueEvent("assigned", task, actor_id, {"assignee_id": diff["assignee_id"]}, chain=chain))
    await events.dispatch(db, IssueEvent("field_changed", task, actor_id, dict(diff), chain=chain))
    return diff


async def transition(db: AsyncSession, task: Task, to_status: str, actor_id: str | None,
                     blocker_note: str | None = None, proof: str | None = None,
                     chain: Chain | None = None, source: str | None = None) -> list[str]:
    """Validate and apply a workflow transition. Returns WIP warnings (empty when none)."""
    project = await db.get(WsProject, task.ws_project_id)
    wf = await get_workflow(db, task.ws_project_id)
    check = await workflow.check_transition(db, task, wf, project, to_status, blocker_note, proof)
    if check.noop:
        return []
    change = workflow.apply_transition(db, task, check.target, actor_id, blocker_note, proof, source)
    await db.flush()
    for uid in await watcher_ids(db, task.id):
        await _notify(db, uid, f"{task.issue_key} → {check.target.name}", f"'{task.title[:80]}' moved to {check.target.name}.",
                      skip=actor_id)
    await events.dispatch(db, IssueEvent("transitioned", task, actor_id, change, chain=chain or Chain()))
    return check.warnings


# ── Comments & mentions ────────────────────────────────────────────────────────

async def add_comment(db: AsyncSession, task: Task, author: User | None, body: str,
                      chain: Chain | None = None) -> tuple[WsComment, list[str]]:
    """Store a comment, notify @mentioned users who can see the issue, and watchers."""
    text = (body or "").strip()
    if not 1 <= len(text) <= 10_000:
        raise HTTPException(422, "Comment must be 1–10000 characters.")
    names = {m.lower() for m in MENTION_RE.findall(text)}
    mentioned: list[User] = []
    if names:
        candidates = (await db.execute(select(User).where(User.is_active.is_(True)))).scalars().all()
        assignee = await db.get(User, task.assignee_id) if task.assignee_id else None
        watchers = await watcher_ids(db, task.id)
        mentioned = [u for u in candidates if u.username.lower() in names
                     and scope.can_view_task(u, task, assignee, watchers)][:20]
    comment = WsComment(task_id=task.id, author_id=author.id if author else None, body=text,
                        mentions=json.dumps([u.id for u in mentioned]) if mentioned else None)
    db.add(comment)
    await db.flush()
    activity.record(db, task.id, author.id if author else None, "comment", None, text[:200], kind="comment",
                    meta={"comment_id": comment.id})
    who = author.full_name if author else "Automation"
    notified = set()
    for u in mentioned:
        if author is None or u.id != author.id:
            await _notify(db, u.id, f"{who} mentioned you on {task.issue_key}", text[:300])
            notified.add(u.id)
    for uid in await watcher_ids(db, task.id):
        if uid not in notified:
            await _notify(db, uid, f"New comment on {task.issue_key}", f"{who}: {text[:200]}", skip=author.id if author else None)
    await events.dispatch(db, IssueEvent("commented", task, author.id if author else None, chain=chain or Chain(),
                                         comment=text))
    return comment, [u.id for u in mentioned]


# ── Watchers & links ───────────────────────────────────────────────────────────

async def add_watcher(db: AsyncSession, task: Task, user_id: str, actor_id: str | None) -> bool:
    if await db.get(WsWatcher, (task.id, user_id)):
        return False
    db.add(WsWatcher(task_id=task.id, user_id=user_id))
    activity.record(db, task.id, actor_id, "watcher", None, user_id, kind="watcher")
    await db.flush()
    return True


async def remove_watcher(db: AsyncSession, task: Task, user_id: str, actor_id: str | None) -> bool:
    row = await db.get(WsWatcher, (task.id, user_id))
    if row is None:
        return False
    await db.delete(row)
    activity.record(db, task.id, actor_id, "watcher", user_id, None, kind="watcher")
    await db.flush()
    return True


async def add_link(db: AsyncSession, task: Task, other: Task, link_type: str, actor_id: str) -> WsIssueLink:
    if other.id == task.id:
        raise HTTPException(422, "An issue cannot link to itself.")
    if link_type in _INVERSE_LINKS:
        source, target, kind = other, task, _INVERSE_LINKS[link_type]
    else:
        source, target, kind = task, other, link_type
    if kind not in ("blocks", "relates", "duplicates"):
        raise HTTPException(422, "link_type must be blocks, is_blocked_by, relates, duplicates or is_duplicated_by.")
    exists = (await db.execute(select(WsIssueLink).where(
        or_(and_(WsIssueLink.source_id == source.id, WsIssueLink.target_id == target.id),
            and_(WsIssueLink.source_id == target.id, WsIssueLink.target_id == source.id)),
        WsIssueLink.link_type == kind))).scalars().first()
    if exists:
        raise HTTPException(409, "These issues are already linked that way.")
    link = WsIssueLink(source_id=source.id, target_id=target.id, link_type=kind, created_by=actor_id)
    db.add(link)
    activity.record(db, task.id, actor_id, "link", None, f"{kind} {other.issue_key}", kind="link")
    await db.flush()
    return link


async def links_for(db: AsyncSession, actor: User, task: Task) -> list[dict]:
    rows = list((await db.execute(select(WsIssueLink).where(
        or_(WsIssueLink.source_id == task.id, WsIssueLink.target_id == task.id)))).scalars().all())
    other_ids = {r.target_id if r.source_id == task.id else r.source_id for r in rows}
    if not other_ids:
        return []
    visible = {t.id: t for t in (await db.execute(
        select(Task).where(Task.id.in_(other_ids), issue_visibility(actor)))).scalars().all()}
    out = []
    for r in rows:
        outward = r.source_id == task.id
        other = visible.get(r.target_id if outward else r.source_id)
        if other is None:
            continue  # never leak keys/titles of out-of-scope issues
        label = {"blocks": ("blocks", "is blocked by"), "relates": ("relates to", "relates to"),
                 "duplicates": ("duplicates", "is duplicated by")}[r.link_type][0 if outward else 1]
        out.append({"id": r.id, "type": r.link_type, "direction": "outward" if outward else "inward", "label": label,
                    "issue": {"id": other.id, "key": other.issue_key, "title": other.title, "status": other.ws_status,
                              "category": other.ws_category}})
    return out


# ── Rank ───────────────────────────────────────────────────────────────────────

async def move_rank(db: AsyncSession, task: Task, before_id: str | None, after_id: str | None) -> float:
    """Place `task` just above `before_id` (or just below `after_id`). Midpoint ranks; renumber on collisions."""
    async def neighbour(ref: str | None) -> Task | None:
        if not ref:
            return None
        t = await db.get(Task, ref)
        if t is None or t.ws_project_id != task.ws_project_id:
            raise HTTPException(422, "Rank neighbour must be in the same project.")
        return t

    for _ in range(2):
        before, after = await neighbour(before_id), await neighbour(after_id)
        if before is not None:
            prev = (await db.execute(select(Task.backlog_rank).where(
                Task.ws_project_id == task.ws_project_id, Task.backlog_rank < before.backlog_rank, Task.id != task.id)
                .order_by(Task.backlog_rank.desc()).limit(1))).scalar_one_or_none()
            lo, hi = (prev if prev is not None else before.backlog_rank - 2 * RANK_STEP), before.backlog_rank
        elif after is not None:
            nxt = (await db.execute(select(Task.backlog_rank).where(
                Task.ws_project_id == task.ws_project_id, Task.backlog_rank > after.backlog_rank, Task.id != task.id)
                .order_by(Task.backlog_rank.asc()).limit(1))).scalar_one_or_none()
            lo, hi = after.backlog_rank, (nxt if nxt is not None else after.backlog_rank + 2 * RANK_STEP)
        else:
            raise HTTPException(422, "Provide before_id or after_id.")
        if hi - lo > 1e-6:
            task.backlog_rank = (lo + hi) / 2.0
            await db.flush()
            return task.backlog_rank
        await renumber_ranks(db, task.ws_project_id)
    raise HTTPException(409, "Could not rank the issue; try again.")  # pragma: no cover


# ── Clone ──────────────────────────────────────────────────────────────────────

async def clone_issue(db: AsyncSession, actor: User, task: Task) -> Task:
    project = await db.get(WsProject, task.ws_project_id)
    clone = await create_issue(db, actor, project, {
        "title": ("CLONE - " + task.title)[:255], "description": task.description, "issue_type": task.issue_type,
        "priority": task.priority, "assignee_id": task.assignee_id, "labels": decode_labels(task.labels),
        "components": decode_labels(task.components), "story_points": task.story_points,
        "estimate_hours": task.estimated_hours, "parent_id": task.parent_id, "due": task.deadline,
        "start": task.start_date,
    })
    await add_link(db, clone, task, "relates", actor.id)
    return clone


# ── Delete / restore (undo) ────────────────────────────────────────────────────

def _row_dict(row) -> dict:
    out = {}
    for col in row.__table__.columns:
        val = getattr(row, col.key)
        out[col.key] = val.isoformat() if isinstance(val, datetime) else val
    return out


def _from_dict(model, data: dict):
    kwargs = {}
    for col in model.__table__.columns:
        if col.key not in data:
            continue
        val = data[col.key]
        if isinstance(col.type, DateTime) and isinstance(val, str):
            val = datetime.fromisoformat(val)
        kwargs[col.key] = val
    return model(**kwargs)


async def delete_issue(db: AsyncSession, task: Task, actor_id: str) -> WsDeletedIssue:
    """Delete an issue, keeping a server-side snapshot so it can be restored within the undo window."""
    links = (await db.execute(select(WsIssueLink).where(
        or_(WsIssueLink.source_id == task.id, WsIssueLink.target_id == task.id)))).scalars().all()
    watchers = (await db.execute(select(WsWatcher).where(WsWatcher.task_id == task.id))).scalars().all()
    comments = (await db.execute(select(WsComment).where(WsComment.task_id == task.id))).scalars().all()
    attachments = (await db.execute(select(WsAttachment).where(WsAttachment.task_id == task.id))).scalars().all()
    children = (await db.execute(select(Task.id).where(Task.parent_id == task.id))).scalars().all()
    payload = {"task": _row_dict(task), "links": [_row_dict(x) for x in links],
               "watchers": [_row_dict(x) for x in watchers], "comments": [_row_dict(x) for x in comments],
               "attachments": [_row_dict(x) for x in attachments], "children": list(children)}
    snap = WsDeletedIssue(task_id=task.id, payload=json.dumps(payload, default=str), deleted_by=actor_id)
    db.add(snap)
    await db.execute(update(Task).where(Task.parent_id == task.id).values(parent_id=None)
                     .execution_options(synchronize_session=False))
    for model, cond in ((WsIssueLink, or_(WsIssueLink.source_id == task.id, WsIssueLink.target_id == task.id)),
                        (WsWatcher, WsWatcher.task_id == task.id), (WsComment, WsComment.task_id == task.id),
                        (WsAttachment, WsAttachment.task_id == task.id)):
        await db.execute(delete(model).where(cond).execution_options(synchronize_session=False))
    await db.delete(task)
    await db.flush()
    return snap


async def restore_issue(db: AsyncSession, snap: WsDeletedIssue, window_minutes: int) -> Task:
    if snap.restored:
        raise HTTPException(409, "This issue was already restored.")
    if ensure_utc(snap.deleted_at) < utcnow() - timedelta(minutes=window_minutes):
        raise HTTPException(410, "The undo window for this delete has passed.")
    data = json.loads(snap.payload)
    if await db.get(Task, data["task"]["id"]):
        raise HTTPException(409, "An issue with this id already exists.")
    task = _from_dict(Task, data["task"])
    db.add(task)
    for model, key in ((WsWatcher, "watchers"), (WsComment, "comments"), (WsAttachment, "attachments")):
        for row in data.get(key, []):
            db.add(_from_dict(model, row))
    for row in data.get("links", []):
        other = row["target_id"] if row["source_id"] == task.id else row["source_id"]
        if await db.get(Task, other):
            db.add(_from_dict(WsIssueLink, row))
    if data.get("children"):
        await db.execute(update(Task).where(Task.id.in_(data["children"]), Task.parent_id.is_(None))
                         .values(parent_id=task.id).execution_options(synchronize_session=False))
    snap.restored = True
    activity.record(db, task.id, snap.deleted_by, None, "deleted", "restored", kind="restore")
    await db.flush()
    return task


async def activity_actor_names(db: AsyncSession, rows: list[WsActivity]) -> dict:
    users = await users_by_id(db, [r.actor_id for r in rows])
    return {uid: u.full_name for uid, u in users.items()}
