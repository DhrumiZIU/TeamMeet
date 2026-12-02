"""
app/services/workspace/sprints.py — sprint lifecycle (planned → active → completed).

  • one active sprint per project
  • start snapshots the committed scope (feeds burndown / velocity / sprint report)
  • complete carries every unfinished issue to the next planned sprint (created on demand), a chosen
    sprint, or the backlog — extending the legacy carry-forward: carry_forward_count is incremented
    and the assignee is notified exactly like POST /tasks/carry-forward does
"""
from __future__ import annotations

import json
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.auth import ensure_utc, utcnow
from app.db.models import Task, User
from app.db.models_workspace import WsProject, WsSprint
from app.services.notifications import push_notification
from app.services.workspace import activity, events
from app.services.workspace.events import IssueEvent

DEFAULT_SPRINT_DAYS = 14


def _snapshot(tasks: list[Task]) -> list[dict]:
    return [{"id": t.id, "key": t.issue_key, "points": float(t.story_points or 0.0), "category": t.ws_category,
             "title": t.title[:120]} for t in tasks]


async def sprint_issues(db: AsyncSession, sprint_id: str) -> list[Task]:
    return list((await db.execute(select(Task).where(Task.sprint_id == sprint_id)
                                  .order_by(Task.backlog_rank.asc().nulls_last()))).scalars().all())


async def create_sprint(db: AsyncSession, project: WsProject, actor: User, name: str | None, goal: str | None,
                        start=None, end=None) -> WsSprint:
    if not name:
        count = (await db.execute(select(func.count(WsSprint.id)).where(WsSprint.project_id == project.id))).scalar_one()
        name = f"{project.key} Sprint {int(count) + 1}"
    if start and end and ensure_utc(end) <= ensure_utc(start):
        raise HTTPException(422, "Sprint end must be after its start.")
    sprint = WsSprint(project_id=project.id, name=name[:120], goal=(goal or None), start_date=start, end_date=end,
                      created_by=actor.id, state="planned")
    db.add(sprint)
    await db.flush()
    return sprint


async def start_sprint(db: AsyncSession, sprint: WsSprint, actor: User) -> WsSprint:
    if sprint.state != "planned":
        raise HTTPException(409, "Only a planned sprint can be started.")
    active = (await db.execute(select(WsSprint.id).where(WsSprint.project_id == sprint.project_id,
                                                         WsSprint.state == "active"))).scalar_one_or_none()
    if active:
        raise HTTPException(409, "This project already has an active sprint. Complete it first.")
    now = utcnow()
    sprint.start_date = ensure_utc(sprint.start_date) or now
    sprint.end_date = ensure_utc(sprint.end_date) or sprint.start_date + timedelta(days=DEFAULT_SPRINT_DAYS)
    sprint.state, sprint.started_at = "active", now
    sprint.start_snapshot = json.dumps(_snapshot(await sprint_issues(db, sprint.id)))
    await db.flush()
    await events.dispatch(db, IssueEvent("sprint_started", None, actor.id, sprint=sprint))
    return sprint


async def _next_sprint(db: AsyncSession, sprint: WsSprint, actor: User) -> WsSprint:
    nxt = (await db.execute(select(WsSprint).where(
        WsSprint.project_id == sprint.project_id, WsSprint.state == "planned", WsSprint.id != sprint.id)
        .order_by(WsSprint.start_date.asc().nulls_last(), WsSprint.created_at.asc()).limit(1))).scalar_one_or_none()
    if nxt:
        return nxt
    project = await db.get(WsProject, sprint.project_id)
    return await create_sprint(db, project, actor, None, None)


async def complete_sprint(db: AsyncSession, sprint: WsSprint, actor: User, carry_to: str = "next") -> dict:
    """Close the sprint; unfinished issues go to `carry_to` = "next" | "backlog" | <planned sprint id>."""
    if sprint.state != "active":
        raise HTTPException(409, "Only the active sprint can be completed.")
    target: WsSprint | None = None
    if carry_to == "next":
        target = await _next_sprint(db, sprint, actor)
    elif carry_to != "backlog":
        target = await db.get(WsSprint, carry_to)
        if target is None or target.project_id != sprint.project_id or target.state != "planned" or target.id == sprint.id:
            raise HTTPException(422, "carry_to must be 'next', 'backlog' or a planned sprint of the same project.")
    issues = await sprint_issues(db, sprint.id)
    done = [t for t in issues if t.ws_category == "done"]
    unfinished = [t for t in issues if t.ws_category != "done"]
    for t in unfinished:
        t.sprint_id = target.id if target else None
        t.carry_forward_count = int(t.carry_forward_count or 0) + 1
        t.notes = f"{t.notes or ''} | Carried forward from {sprint.name} (x{t.carry_forward_count})".strip(" |")[:4000]
        activity.record(db, t.id, actor.id, "sprint", sprint.name, target.name if target else "Backlog", kind="sprint",
                        meta={"carried": True, "carry_forward_count": t.carry_forward_count})
        if t.assignee_id:
            await push_notification(db, t.assignee_id, f"Carried Forward: {t.title[:35]}",
                                    f"{t.issue_key} moved from {sprint.name} to {target.name if target else 'the backlog'} "
                                    f"(carry-forward #{t.carry_forward_count}).", category="carry_forward",
                                    link_section="workspace")
    sprint.state, sprint.completed_at = "completed", utcnow()
    sprint.end_snapshot = json.dumps({"completed": _snapshot(done), "carried": _snapshot(unfinished),
                                      "target": target.id if target else None,
                                      "target_name": target.name if target else "Backlog"})
    await db.flush()
    await events.dispatch(db, IssueEvent("sprint_completed", None, actor.id, sprint=sprint))
    return {"completed": len(done), "carried": len(unfinished), "target_sprint_id": target.id if target else None,
            "target_name": target.name if target else "Backlog"}


async def sprint_to_dict(db: AsyncSession, sprint: WsSprint) -> dict:
    rows = (await db.execute(select(Task.ws_category, func.count(Task.id), func.coalesce(func.sum(Task.story_points), 0))
                             .where(Task.sprint_id == sprint.id).group_by(Task.ws_category))).all()
    counts = {cat or "todo": int(n) for cat, n, _ in rows}
    points = {cat or "todo": float(p) for cat, _, p in rows}
    return {
        "id": sprint.id, "project_id": sprint.project_id, "name": sprint.name, "goal": sprint.goal, "state": sprint.state,
        "start_date": ensure_utc(sprint.start_date).isoformat() if sprint.start_date else None,
        "end_date": ensure_utc(sprint.end_date).isoformat() if sprint.end_date else None,
        "completed_at": ensure_utc(sprint.completed_at).isoformat() if sprint.completed_at else None,
        "issue_count": sum(counts.values()), "counts": counts, "points": points,
        "total_points": round(sum(points.values()), 2), "done_points": round(points.get("done", 0.0), 2),
    }
