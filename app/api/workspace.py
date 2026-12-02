"""
app/api/workspace.py — Local Sprint & Project Workspace API (prefix /workspace).

Roles: manager, sub_manager, employee (read/write within scope), auditor (read-only everywhere),
admin (org-wide). Zero external issue-tracker connections.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security import ratelimit, scope
from app.core.security.audit import write_audit
from app.core.security.auth import ensure_utc, require_roles, require_step_up, utcnow
from app.core.security.uploads import attachment_response, resolve_stored, save_upload
from app.db.models import RoleEnum, Task, User
from app.db.models_workspace import (
    WsAttachment,
    WsAutomationLog,
    WsAutomationRule,
    WsComment,
    WsDeletedIssue,
    WsIssueLink,
    WsProject,
    WsSavedFilter,
    WsSprint,
)
from app.db.session import get_db
from app.services.workspace import (
    access,
    activity,
    automation,
    issues,
    jql,
    projects,
    reports,
    sprints,
    teams_templates,
    workflow,
)
from app.services.workspace.constants import (
    CATEGORIES,
    ISSUE_TYPES,
    LINK_INPUT_TYPES,
    PRIORITIES,
    PROJECT_KEY_RE,
    decode_labels,
)
from app.services.workspace.jql_compile import CompileContext, compile_query

router = APIRouter(prefix="/workspace", tags=["workspace"])

_ALL = (RoleEnum.employee, RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor)
_SUPERVISORS = (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin)
require_member = require_roles(*_ALL)
require_supervisor_or_auditor = require_roles(*_SUPERVISORS, RoleEnum.auditor)
require_org_manager = require_roles(RoleEnum.manager, RoleEnum.admin)
MAX_BULK = 200
MAX_BOARD = 500


# ── Shared dependencies ────────────────────────────────────────────────────────

async def ready_db(db: AsyncSession = Depends(get_db)) -> AsyncSession:
    """DB session after lazy key back-fill + legacy-status reconcile (idempotent, cheap)."""
    await projects.ensure_ready(db)
    return db


class Page:
    def __init__(self, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=1_000_000)):
        self.limit, self.offset = limit, offset

    def wrap(self, items: list, total: int) -> dict:
        return {"items": items, "total": int(total), "limit": self.limit, "offset": self.offset}


async def _count(db: AsyncSession, stmt) -> int:
    return int((await db.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))).scalar_one())


def _undo_minutes() -> int:
    return int((get_config().get("workspace", {}) or {}).get("undo_window_minutes", 60))


def _compile(q: str | None, actor: User) -> tuple[Any, list]:
    try:
        return compile_query(jql.parse(q or ""), CompileContext(actor.id, utcnow()))
    except jql.QueryError as e:
        raise HTTPException(status_code=422, detail=e.to_dict()) from e


async def _check_assignee(db: AsyncSession, actor: User, assignee_id: str | None) -> None:
    """Employees may only assign to themselves; supervisors to users they manage (dept-isolated)."""
    if not assignee_id or assignee_id == actor.id:
        return
    target = await db.get(User, assignee_id)
    if actor.role == RoleEnum.employee:
        raise HTTPException(403, "Employees can only assign issues to themselves.")
    scope.require_manage_user(actor, target)


# ── Meta ───────────────────────────────────────────────────────────────────────

@router.get("/meta")
async def meta(actor: User = Depends(require_member)):
    return {
        "issue_types": list(ISSUE_TYPES), "priorities": list(PRIORITIES), "categories": list(CATEGORIES),
        "link_types": list(LINK_INPUT_TYPES), "query_fields": {k: list(v.ops) for k, v in jql.FIELDS.items() if v.ops},
        "query_functions": sorted(jql.FUNCTIONS), "automation_triggers": list(automation.TRIGGERS),
        "automation_actions": list(automation.ACTIONS), "automation_set_fields": list(automation.SET_FIELDS),
        "notify_targets": list(automation.NOTIFY_TARGETS), "teams_events": list(teams_templates.TEMPLATE_EVENTS),
        "teams_placeholders": list(teams_templates.PLACEHOLDERS),
        "me": {"id": actor.id, "role": actor.role.value, "full_name": actor.full_name, "username": actor.username},
    }


# ── Projects & workflow ────────────────────────────────────────────────────────

class ProjectCreate(BaseModel):
    key: str = Field(..., min_length=2, max_length=10)
    name: str = Field(..., min_length=2, max_length=120)
    description: str | None = Field(None, max_length=2000)
    department: str | None = Field(None, max_length=128)
    lead_id: str | None = None


class ProjectPatch(BaseModel):
    name: str | None = Field(None, min_length=2, max_length=120)
    description: str | None = Field(None, max_length=2000)
    lead_id: str | None = None
    wip_mode: str | None = Field(None, pattern="^(warn|reject)$")
    require_proof_for_done: bool | None = None
    archived: bool | None = None


def _project_dict(p: WsProject, actor: User) -> dict:
    return {"id": p.id, "key": p.key, "name": p.name, "description": p.description, "department": p.department,
            "lead_id": p.lead_id, "is_default": bool(p.is_default), "wip_mode": p.wip_mode,
            "require_proof_for_done": bool(p.require_proof_for_done), "archived": bool(p.archived),
            "issue_count": int(p.next_number or 0),
            "can_manage": access.can_manage_project(actor, p) and actor.role != RoleEnum.auditor,
            "can_configure": access.can_configure_project(actor, p) and actor.role != RoleEnum.auditor}


@router.get("/projects")
async def list_projects(page: Page = Depends(), db: AsyncSession = Depends(ready_db),
                        actor: User = Depends(require_member)):
    stmt = select(WsProject).where(access.project_visibility(actor)).order_by(WsProject.is_default.desc(), WsProject.key)
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all()
    return page.wrap([_project_dict(p, actor) for p in rows], await _count(db, stmt))


@router.post("/projects", status_code=201)
async def create_project(body: ProjectCreate, request: Request, db: AsyncSession = Depends(ready_db),
                         actor: User = Depends(require_roles(*_SUPERVISORS))):
    scope.deny_read_only(actor)
    key = body.key.strip().upper()
    if not PROJECT_KEY_RE.match(key):
        raise HTTPException(422, "Project key must be 2–10 letters/digits starting with a letter (e.g. TM).")
    if (await db.execute(select(WsProject.id).where(WsProject.key == key))).scalar_one_or_none():
        raise HTTPException(409, f"Project key {key} is already used.")
    dept = body.department
    if actor.role == RoleEnum.sub_manager:
        dept = actor.department  # department isolation: sub-managers only create projects for their own team
    if body.lead_id:
        scope.require_view_user(actor, await db.get(User, body.lead_id))
    project = await projects.create_project(db, key, body.name.strip(), actor.id, body.description, dept, body.lead_id)
    await write_audit(db, "ws_project_created", actor_id=actor.id, target_id=project.id,
                      details={"key": key, "department": dept}, request=request)
    await db.commit()
    return _project_dict(project, actor)


@router.patch("/projects/{project_id}")
async def update_project(project_id: str, body: ProjectPatch, request: Request, db: AsyncSession = Depends(ready_db),
                         actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    access.require_configure_project(actor, project)
    data = body.model_dump(exclude_unset=True)
    if data.get("lead_id"):
        scope.require_view_user(actor, await db.get(User, data["lead_id"]))
    for k, v in data.items():
        setattr(project, k, v)
    await write_audit(db, "ws_project_updated", actor_id=actor.id, target_id=project.id, details=data, request=request)
    await db.commit()
    return _project_dict(project, actor)


class WorkflowBody(BaseModel):
    statuses: list[dict] = Field(..., max_length=20)
    transitions: list[dict] = Field(default_factory=list, max_length=400)
    wip_mode: str | None = Field(None, pattern="^(warn|reject)$")
    require_proof_for_done: bool | None = None


@router.get("/projects/{project_id}/workflow")
async def get_project_workflow(project_id: str, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    return workflow.workflow_to_dict(await projects.get_workflow(db, project.id), project)


@router.put("/projects/{project_id}/workflow")
async def put_project_workflow(project_id: str, body: WorkflowBody, request: Request,
                               db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    access.require_configure_project(actor, project)
    wf = await workflow.replace_workflow(db, project, body.statuses, body.transitions)
    if body.wip_mode:
        project.wip_mode = body.wip_mode
    if body.require_proof_for_done is not None:
        project.require_proof_for_done = body.require_proof_for_done
    await write_audit(db, "ws_workflow_updated", actor_id=actor.id, target_id=project.id,
                      details={"statuses": [s.name for s in wf.statuses], "transitions": len(wf.transitions),
                               "wip_mode": project.wip_mode, "require_proof": project.require_proof_for_done},
                      request=request)
    await db.commit()
    return workflow.workflow_to_dict(wf, project)


# ── Users (pickers / @mentions) ────────────────────────────────────────────────

@router.get("/users")
async def list_users(q: str = Query("", max_length=64), page: Page = Depends(), db: AsyncSession = Depends(get_db),
                     actor: User = Depends(require_member)):
    stmt = scope.scope_users(select(User).where(User.is_active.is_(True), User.role != RoleEnum.auditor), actor)
    if q.strip():
        pat = "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        stmt = stmt.where(or_(func.lower(User.username).like(pat, escape="\\"), func.lower(User.full_name).like(pat, escape="\\")))
    stmt = stmt.order_by(User.full_name)
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all()
    return page.wrap([{"id": u.id, "username": u.username, "full_name": u.full_name, "role": u.role.value,
                       "department": u.department} for u in rows], await _count(db, stmt))


# ── Issues: list / search / validate ───────────────────────────────────────────

@router.get("/issues")
async def list_issues(project_id: str | None = None, sprint_id: str | None = None, backlog: bool = False,
                      q: str | None = Query(None, max_length=jql.MAX_QUERY_LENGTH), page: Page = Depends(),
                      db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    where, order = _compile(q, actor)
    stmt = select(Task).where(access.issue_visibility(actor), where)
    if project_id:
        await access.load_project(db, actor, project_id)
        stmt = stmt.where(Task.ws_project_id == project_id)
    if sprint_id:
        stmt = stmt.where(Task.sprint_id == sprint_id)
    elif backlog:
        stmt = stmt.where(Task.sprint_id.is_(None), or_(Task.ws_category.is_(None), Task.ws_category != "done"))
    stmt = stmt.order_by(*(order or [Task.backlog_rank.asc().nulls_last() if (backlog or sprint_id) else Task.created_at.desc()]),
                         Task.id)
    rows = list((await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all())
    return page.wrap(await issues.summaries(db, rows), await _count(db, stmt))


class QueryBody(BaseModel):
    q: str = Field("", max_length=jql.MAX_QUERY_LENGTH)


@router.post("/query/validate")
async def validate_query(body: QueryBody, actor: User = Depends(require_member)):
    try:
        parsed = jql.parse(body.q)
        compile_query(parsed, CompileContext(actor.id, utcnow()))
    except jql.QueryError as e:
        return {"ok": False, "error": e.to_dict()}
    return {"ok": True, "error": None}


# ── Issues: create / read / update ─────────────────────────────────────────────

class IssueCreate(BaseModel):
    project_id: str | None = None
    title: str = Field(..., min_length=2, max_length=255)
    description: str | None = Field(None, max_length=20000)
    issue_type: str = "Task"
    priority: str = "Medium"
    assignee_id: str | None = None
    labels: list[str] = Field(default_factory=list, max_length=30)
    components: list[str] = Field(default_factory=list, max_length=30)
    story_points: float | None = None
    estimate_hours: float | None = None
    parent_id: str | None = None
    sprint_id: str | None = None
    due: str | None = None
    start: str | None = None


async def _issue_detail(db: AsyncSession, actor: User, task: Task) -> dict:
    users = await issues.users_by_id(db, [task.assignee_id, task.created_by])
    out = issues.to_summary(task, users)
    out["description"] = task.description or ""
    watchers = await access.watcher_ids(db, task.id)
    wusers = await issues.users_by_id(db, watchers)
    out["watchers"] = [{"id": u, "name": wusers[u].full_name if u in wusers else "Unknown"} for u in watchers]
    out["is_watching"] = actor.id in watchers
    out["links"] = await issues.links_for(db, actor, task)
    children = (await db.execute(select(Task).where(Task.parent_id == task.id, access.issue_visibility(actor))
                                 .order_by(Task.issue_number).limit(200))).scalars().all()
    out["children"] = await issues.summaries(db, list(children))
    parent = (await db.execute(select(Task).where(Task.id == task.parent_id, access.issue_visibility(actor)))
              ).scalar_one_or_none() if task.parent_id else None
    out["parent"] = {"id": parent.id, "key": parent.issue_key, "title": parent.title} if parent else None
    sprint = await db.get(WsSprint, task.sprint_id) if task.sprint_id else None
    out["sprint"] = {"id": sprint.id, "name": sprint.name, "state": sprint.state} if sprint else None
    atts = (await db.execute(select(WsAttachment).where(WsAttachment.task_id == task.id)
                             .order_by(WsAttachment.created_at))).scalars().all()
    out["attachments"] = [{"id": a.id, "name": a.original_name, "size": a.size, "kind": a.kind,
                           "created_at": ensure_utc(a.created_at).isoformat()} for a in atts]
    out["comment_count"] = int((await db.execute(select(func.count(WsComment.id)).where(WsComment.task_id == task.id))).scalar_one())
    wf = await projects.get_workflow(db, task.ws_project_id)
    out["transitions"] = [{"name": s.name, "category": s.category} for s in wf.statuses
                          if s.name != task.ws_status and wf.allows(task.ws_status, s.name)]
    can_write = await access.can_write_issue(db, actor, task)
    assignee = await db.get(User, task.assignee_id) if task.assignee_id else None
    out["permissions"] = {"can_edit": can_write, "can_comment": actor.role != RoleEnum.auditor,
                          "can_delete": scope.can_edit_task(actor, task, assignee),
                          "can_assign_others": actor.role in _SUPERVISORS}
    return out


@router.post("/issues", status_code=201)
async def create_issue(body: IssueCreate, request: Request, db: AsyncSession = Depends(ready_db),
                       actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    project = (await access.load_project(db, actor, body.project_id) if body.project_id
               else await projects.ensure_default_project(db))
    await _check_assignee(db, actor, body.assignee_id)
    task = await issues.create_issue(db, actor, project, body.model_dump())
    await write_audit(db, "ws_issue_created", actor_id=actor.id, target_id=task.id,
                      details={"key": task.issue_key, "type": task.issue_type}, request=request)
    await db.commit()
    return await _issue_detail(db, actor, task)


@router.get("/issues/{ref}")
async def get_issue(ref: str, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    return await _issue_detail(db, actor, await access.load_issue(db, actor, ref))


class IssuePatch(BaseModel):
    title: str | None = Field(None, max_length=255)
    description: str | None = Field(None, max_length=20000)
    priority: str | None = None
    issue_type: str | None = None
    labels: list[str] | None = Field(None, max_length=30)
    components: list[str] | None = Field(None, max_length=30)
    story_points: float | None = None
    estimated_hours: float | None = None
    remaining_hours: float | None = None
    logged_minutes: float | None = None
    assignee_id: str | None = None
    sprint_id: str | None = None
    parent_id: str | None = None
    deadline: str | None = None
    start_date: str | None = None


@router.patch("/issues/{ref}")
async def update_issue(ref: str, body: IssuePatch, db: AsyncSession = Depends(ready_db),
                       actor: User = Depends(require_member)):
    task = await access.load_issue(db, actor, ref)
    await access.require_write_issue(db, actor, task)
    changes = body.model_dump(exclude_unset=True)
    if "assignee_id" in changes and changes["assignee_id"] != task.assignee_id:
        await _check_assignee(db, actor, changes["assignee_id"])
    diff = await issues.update_fields(db, task, changes, actor.id)
    await db.commit()
    out = await _issue_detail(db, actor, task)
    out["changed"] = sorted(diff)
    return out


class TransitionBody(BaseModel):
    status: str = Field(..., min_length=1, max_length=64)
    blocker_note: str | None = Field(None, max_length=2000)
    proof: str | None = Field(None, max_length=4000)


@router.post("/issues/{ref}/transition")
async def transition_issue(ref: str, body: TransitionBody, db: AsyncSession = Depends(ready_db),
                           actor: User = Depends(require_member)):
    task = await access.load_issue(db, actor, ref)
    await access.require_write_issue(db, actor, task)
    warnings = await issues.transition(db, task, body.status, actor.id, body.blocker_note, body.proof)
    await db.commit()
    out = await _issue_detail(db, actor, task)
    out["warnings"] = warnings
    return out


class RankBody(BaseModel):
    before_id: str | None = None
    after_id: str | None = None


@router.post("/issues/{ref}/rank")
async def rank_issue(ref: str, body: RankBody, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    task = await access.load_issue(db, actor, ref)
    await access.require_write_issue(db, actor, task)
    rank = await issues.move_rank(db, task, body.before_id, body.after_id)
    await db.commit()
    return {"id": task.id, "rank": rank}


@router.post("/issues/{ref}/clone", status_code=201)
async def clone_issue(ref: str, request: Request, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    task = await access.load_issue(db, actor, ref)
    if actor.role == RoleEnum.employee and task.assignee_id not in (None, actor.id):
        raise HTTPException(403, "Employees can only clone their own issues.")
    clone = await issues.clone_issue(db, actor, task)
    await write_audit(db, "ws_issue_created", actor_id=actor.id, target_id=clone.id,
                      details={"key": clone.issue_key, "cloned_from": task.issue_key}, request=request)
    await db.commit()
    return await _issue_detail(db, actor, clone)


@router.delete("/issues/{ref}")
async def delete_issue(ref: str, request: Request, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    task = await access.load_issue(db, actor, ref)
    await access.require_supervise_issue(db, actor, task)
    key = task.issue_key
    snap = await issues.delete_issue(db, task, actor.id)
    await write_audit(db, "ws_issue_deleted", actor_id=actor.id, target_id=snap.task_id, details={"key": key},
                      request=request)
    await db.commit()
    return {"deleted": key, "undo_id": snap.id, "undo_window_minutes": _undo_minutes()}


class TrashBody(BaseModel):
    trash_ids: list[str] = Field(..., min_length=1, max_length=MAX_BULK)


@router.post("/trash/restore")
async def restore_deleted(body: TrashBody, request: Request, db: AsyncSession = Depends(ready_db),
                          actor: User = Depends(require_roles(*_SUPERVISORS))):
    scope.deny_read_only(actor)
    restored = []
    for tid in body.trash_ids:
        snap = await db.get(WsDeletedIssue, tid)
        if snap is None or (snap.deleted_by != actor.id and actor.role not in scope.ORG_WIDE):
            raise HTTPException(404, "Nothing to restore")
        task = await issues.restore_issue(db, snap, _undo_minutes())
        restored.append(task.issue_key)
    await write_audit(db, "ws_issue_restored", actor_id=actor.id, details={"keys": restored}, request=request)
    await db.commit()
    return {"restored": restored}


# ── Activity, comments, watchers, links, attachments ───────────────────────────

@router.get("/issues/{ref}/activity")
async def issue_activity(ref: str, page: Page = Depends(), db: AsyncSession = Depends(ready_db),
                         actor: User = Depends(require_member)):
    task = await access.load_issue(db, actor, ref)
    rows, total = await activity.list_for_issue(db, task.id, page.limit, page.offset)
    names = await issues.activity_actor_names(db, rows)
    return page.wrap([activity.to_dict(r, names) for r in rows], total)


@router.get("/issues/{ref}/comments")
async def list_comments(ref: str, page: Page = Depends(), db: AsyncSession = Depends(ready_db),
                        actor: User = Depends(require_member)):
    task = await access.load_issue(db, actor, ref)
    stmt = select(WsComment).where(WsComment.task_id == task.id).order_by(WsComment.created_at.asc(), WsComment.id)
    rows = list((await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all())
    users = await issues.users_by_id(db, [c.author_id for c in rows])
    return page.wrap([{"id": c.id, "body": c.body, "author_id": c.author_id,
                       "author_name": users[c.author_id].full_name if c.author_id in users else "Automation",
                       "mentions": json.loads(c.mentions or "[]"),
                       "created_at": ensure_utc(c.created_at).isoformat(),
                       "can_delete": actor.role != RoleEnum.auditor and (c.author_id == actor.id or actor.role in _SUPERVISORS)}
                      for c in rows], await _count(db, stmt))


class CommentBody(BaseModel):
    body: str = Field(..., min_length=1, max_length=10000)


@router.post("/issues/{ref}/comments", status_code=201)
async def add_comment(ref: str, body: CommentBody, db: AsyncSession = Depends(ready_db),
                      actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    task = await access.load_issue(db, actor, ref)
    comment, mentioned = await issues.add_comment(db, task, actor, body.body)
    await db.commit()
    return {"id": comment.id, "mentioned_user_ids": mentioned}


@router.delete("/comments/{comment_id}")
async def delete_comment(comment_id: str, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    comment = await db.get(WsComment, comment_id)
    if comment is None:
        raise HTTPException(404, "Comment not found")
    task = await access.load_issue(db, actor, comment.task_id)
    if comment.author_id != actor.id:
        await access.require_supervise_issue(db, actor, task)
    await db.delete(comment)
    activity.record(db, task.id, actor.id, "comment", comment.body[:200], None, kind="comment")
    await db.commit()
    return {"deleted": comment_id}


class WatchBody(BaseModel):
    user_id: str | None = None


@router.post("/issues/{ref}/watchers")
async def add_watcher(ref: str, body: WatchBody, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    task = await access.load_issue(db, actor, ref)
    uid = body.user_id or actor.id
    if uid != actor.id:  # only supervisors may add someone else (it grants that user visibility)
        scope.require_manage_user(actor, await db.get(User, uid))
    added = await issues.add_watcher(db, task, uid, actor.id)
    await db.commit()
    return {"watching": True, "added": added}


@router.delete("/issues/{ref}/watchers/{user_id}")
async def remove_watcher(ref: str, user_id: str, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    task = await access.load_issue(db, actor, ref)
    if user_id != actor.id:
        await access.require_supervise_issue(db, actor, task)
    removed = await issues.remove_watcher(db, task, user_id, actor.id)
    await db.commit()
    return {"removed": removed}


class LinkBody(BaseModel):
    target: str = Field(..., min_length=1, max_length=64)
    link_type: str = Field(..., pattern="^(blocks|is_blocked_by|relates|duplicates|is_duplicated_by)$")


@router.post("/issues/{ref}/links", status_code=201)
async def add_link(ref: str, body: LinkBody, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    task = await access.load_issue(db, actor, ref)
    await access.require_write_issue(db, actor, task)
    other = await access.load_issue(db, actor, body.target)
    link = await issues.add_link(db, task, other, body.link_type, actor.id)
    await db.commit()
    return {"id": link.id, "links": await issues.links_for(db, actor, task)}


@router.delete("/links/{link_id}")
async def delete_link(link_id: str, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    link = await db.get(WsIssueLink, link_id)
    if link is None:
        raise HTTPException(404, "Link not found")
    task = await access.load_issue(db, actor, link.source_id)
    await access.require_write_issue(db, actor, task)
    await db.delete(link)
    activity.record(db, task.id, actor.id, "link", link.link_type, None, kind="link")
    await db.commit()
    return {"deleted": link_id}


@router.post("/issues/{ref}/attachments", status_code=201)
async def upload_attachment(ref: str, request: Request, file: UploadFile = File(...), db: AsyncSession = Depends(ready_db),
                            actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    ratelimit.enforce(request, "ws_upload", subject=actor.id)
    task = await access.load_issue(db, actor, ref)
    stored = await save_upload(file, "attachments")
    att = WsAttachment(task_id=task.id, uploader_id=actor.id, stored_name=stored.stored_name,
                       original_name=stored.original_name, size=stored.size, sha256=stored.sha256, kind=stored.kind)
    db.add(att)
    activity.record(db, task.id, actor.id, "attachment", None, stored.original_name, kind="attachment")
    await db.commit()
    return {"id": att.id, "name": att.original_name, "size": att.size, "kind": att.kind}


@router.get("/attachments/{attachment_id}")
async def download_attachment(attachment_id: str, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    att = await db.get(WsAttachment, attachment_id)
    if att is None:
        raise HTTPException(404, "Not found")
    await access.load_issue(db, actor, att.task_id)
    return attachment_response(resolve_stored("attachments", att.stored_name), att.original_name)


@router.delete("/attachments/{attachment_id}")
async def delete_attachment(attachment_id: str, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    att = await db.get(WsAttachment, attachment_id)
    if att is None:
        raise HTTPException(404, "Not found")
    task = await access.load_issue(db, actor, att.task_id)
    if att.uploader_id != actor.id:
        await access.require_supervise_issue(db, actor, task)
    try:
        resolve_stored("attachments", att.stored_name).unlink(missing_ok=True)
    except HTTPException:
        pass  # file already gone
    await db.delete(att)
    activity.record(db, task.id, actor.id, "attachment", att.original_name, None, kind="attachment")
    await db.commit()
    return {"deleted": attachment_id}


# ── Bulk edit / delete / restore ───────────────────────────────────────────────

class BulkSet(BaseModel):
    status: str | None = Field(None, max_length=64)
    assignee_id: str | None = None
    unassign: bool = False
    priority: str | None = None
    labels_add: list[str] = Field(default_factory=list, max_length=20)
    labels_remove: list[str] = Field(default_factory=list, max_length=20)
    sprint_id: str | None = None
    to_backlog: bool = False
    blocker_note: str | None = Field(None, max_length=2000)


class BulkBody(BaseModel):
    issue_ids: list[str] = Field(..., min_length=1, max_length=MAX_BULK)
    set: BulkSet


_RESTORABLE = ("priority", "labels", "assignee_id", "sprint_id")


async def _bulk_targets(db: AsyncSession, actor: User, ids: list[str]) -> list[Task]:
    rows = list((await db.execute(select(Task).where(Task.id.in_(set(ids)), access.issue_visibility(actor)))).scalars().all())
    return [t for t in rows if await access.can_write_issue(db, actor, t)]


@router.post("/issues/bulk")
async def bulk_update(body: BulkBody, request: Request, db: AsyncSession = Depends(ready_db),
                      actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    s = body.set
    if s.assignee_id:
        await _check_assignee(db, actor, s.assignee_id)
    targets = await _bulk_targets(db, actor, body.issue_ids)
    updated, errors, undo = [], [], []
    for t in targets:
        before = {"priority": t.priority, "labels": decode_labels(t.labels), "assignee_id": t.assignee_id,
                  "sprint_id": t.sprint_id, "status": t.ws_status}
        changes: dict = {}
        if s.priority:
            changes["priority"] = s.priority
        if s.assignee_id or s.unassign:
            changes["assignee_id"] = None if s.unassign else s.assignee_id
        if s.labels_add or s.labels_remove:
            labels = [x for x in decode_labels(t.labels) if x not in {y.lower() for y in s.labels_remove}]
            changes["labels"] = labels + list(s.labels_add)
        if s.sprint_id or s.to_backlog:
            changes["sprint_id"] = None if s.to_backlog else s.sprint_id
        try:
            if changes:
                await issues.update_fields(db, t, changes, actor.id)
            if s.status:
                await issues.transition(db, t, s.status, actor.id, blocker_note=s.blocker_note)
            updated.append(t.id)
            undo.append({"id": t.id, "fields": before})
        except HTTPException as e:
            errors.append({"id": t.id, "key": t.issue_key, "error": e.detail})
    skipped = len(set(body.issue_ids)) - len(targets)
    await write_audit(db, "ws_issues_bulk_updated", actor_id=actor.id,
                      details={"count": len(updated), "skipped": skipped, "set": s.model_dump(exclude_defaults=True)},
                      request=request)
    await db.commit()
    return {"updated": updated, "skipped": skipped, "errors": errors, "undo": undo}


class RestoreItem(BaseModel):
    id: str
    fields: dict


class RestoreFieldsBody(BaseModel):
    items: list[RestoreItem] = Field(..., min_length=1, max_length=MAX_BULK)


@router.post("/issues/restore-fields")
async def restore_fields(body: RestoreFieldsBody, request: Request, db: AsyncSession = Depends(ready_db),
                         actor: User = Depends(require_member)):
    """Undo for bulk edits: re-apply the `before` values returned by /issues/bulk (same permission checks)."""
    scope.deny_read_only(actor)
    by_id = {i.id: i.fields for i in body.items}
    restored = 0
    for t in await _bulk_targets(db, actor, list(by_id)):
        f = by_id[t.id]
        changes = {k: f[k] for k in _RESTORABLE if k in f}
        if "assignee_id" in changes and changes["assignee_id"] != t.assignee_id:
            await _check_assignee(db, actor, changes["assignee_id"])
        try:
            await issues.update_fields(db, t, changes, actor.id)
            if f.get("status") and f["status"] != t.ws_status:
                await issues.transition(db, t, f["status"], actor.id, blocker_note=t.issue_note or "Restored by undo")
            restored += 1
        except HTTPException:
            continue
    await write_audit(db, "ws_issues_bulk_restored", actor_id=actor.id, details={"count": restored}, request=request)
    await db.commit()
    return {"restored": restored}


class BulkDeleteBody(BaseModel):
    issue_ids: list[str] = Field(..., min_length=1, max_length=MAX_BULK)


@router.post("/issues/bulk-delete")
async def bulk_delete(body: BulkDeleteBody, request: Request, db: AsyncSession = Depends(ready_db),
                      actor: User = Depends(require_step_up(*_SUPERVISORS))):
    scope.deny_read_only(actor)
    rows = list((await db.execute(select(Task).where(Task.id.in_(set(body.issue_ids)),
                                                     access.issue_visibility(actor)))).scalars().all())
    trash, keys = [], []
    for t in rows:
        assignee = await db.get(User, t.assignee_id) if t.assignee_id else None
        if not scope.can_edit_task(actor, t, assignee):
            continue
        keys.append(t.issue_key)
        trash.append((await issues.delete_issue(db, t, actor.id)).id)
    await write_audit(db, "ws_issues_bulk_deleted", actor_id=actor.id, details={"keys": keys}, request=request)
    await db.commit()
    return {"deleted": keys, "undo_ids": trash, "skipped": len(set(body.issue_ids)) - len(keys),
            "undo_window_minutes": _undo_minutes()}


# ── Board & backlog ────────────────────────────────────────────────────────────

async def _active_sprint(db: AsyncSession, project_id: str) -> WsSprint | None:
    return (await db.execute(select(WsSprint).where(WsSprint.project_id == project_id, WsSprint.state == "active")
                             .limit(1))).scalar_one_or_none()


@router.get("/board")
async def board(project_id: str, sprint_id: str | None = None, all_issues: bool = False,
                q: str | None = Query(None, max_length=jql.MAX_QUERY_LENGTH),
                limit: int = Query(MAX_BOARD, ge=1, le=MAX_BOARD), offset: int = Query(0, ge=0),
                db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    wf = await projects.get_workflow(db, project.id)
    sprint = await db.get(WsSprint, sprint_id) if sprint_id else await _active_sprint(db, project.id)
    if sprint is not None and sprint.project_id != project.id:
        raise HTTPException(404, "Sprint not found")
    where, order = _compile(q, actor)
    stmt = select(Task).where(Task.ws_project_id == project.id, access.issue_visibility(actor), where)
    if sprint is not None and not all_issues:
        stmt = stmt.where(Task.sprint_id == sprint.id)
    stmt = stmt.order_by(*(order or [Task.backlog_rank.asc().nulls_last()]), Task.id)
    rows = list((await db.execute(stmt.limit(limit).offset(offset))).scalars().all())
    in_column = Task.sprint_id == sprint.id if sprint else Task.sprint_id.is_(None)  # same scope as WIP checks
    counts = {(s or "").lower(): n for s, n in (await db.execute(
        select(Task.ws_status, func.count(Task.id)).where(Task.ws_project_id == project.id, in_column)
        .group_by(Task.ws_status))).all()}
    columns = [{"status": s.name, "category": s.category, "wip_limit": s.wip_limit,
                "count": counts.get(s.name.lower(), 0),
                "over_limit": bool(s.wip_limit and counts.get(s.name.lower(), 0) > s.wip_limit)} for s in wf.statuses]
    return {"project": _project_dict(project, actor),
            "sprint": await sprints.sprint_to_dict(db, sprint) if sprint else None,
            "columns": columns, "transitions": [{"from_status": t.from_status, "to_status": t.to_status} for t in wf.transitions],
            "issues": await issues.summaries(db, rows), "total": await _count(db, stmt), "limit": limit, "offset": offset}


@router.get("/backlog")
async def backlog(project_id: str, page: Page = Depends(), db: AsyncSession = Depends(ready_db),
                  actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    open_sprints = list((await db.execute(select(WsSprint).where(WsSprint.project_id == project.id,
                                                                 WsSprint.state != "completed")
                                          .order_by(WsSprint.state.asc(), WsSprint.start_date.asc().nulls_last(),
                                                    WsSprint.created_at))).scalars().all())
    out_sprints = []
    for sp in open_sprints:
        rows = list((await db.execute(select(Task).where(Task.sprint_id == sp.id, access.issue_visibility(actor))
                                      .order_by(Task.backlog_rank.asc().nulls_last()).limit(MAX_BOARD))).scalars().all())
        out_sprints.append({**(await sprints.sprint_to_dict(db, sp)), "issues": await issues.summaries(db, rows)})
    stmt = (select(Task).where(Task.ws_project_id == project.id, Task.sprint_id.is_(None), access.issue_visibility(actor),
                               or_(Task.ws_category.is_(None), Task.ws_category != "done"))
            .order_by(Task.backlog_rank.asc().nulls_last(), Task.id))
    rows = list((await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all())
    return {"project": _project_dict(project, actor), "sprints": out_sprints,
            "backlog": page.wrap(await issues.summaries(db, rows), await _count(db, stmt))}


# ── Sprints ────────────────────────────────────────────────────────────────────

class SprintCreate(BaseModel):
    name: str | None = Field(None, max_length=120)
    goal: str | None = Field(None, max_length=2000)
    start_date: datetime | None = None
    end_date: datetime | None = None


class SprintComplete(BaseModel):
    carry_to: str = Field("next", max_length=64)


async def _load_sprint(db: AsyncSession, actor: User, sprint_id: str) -> tuple[WsSprint, WsProject]:
    sprint = await db.get(WsSprint, sprint_id)
    if sprint is None:
        raise HTTPException(404, "Sprint not found")
    return sprint, await access.load_project(db, actor, sprint.project_id)


@router.get("/projects/{project_id}/sprints")
async def list_sprints(project_id: str, state: str | None = Query(None, pattern="^(planned|active|completed)$"),
                       page: Page = Depends(), db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    stmt = select(WsSprint).where(WsSprint.project_id == project.id)
    if state:
        stmt = stmt.where(WsSprint.state == state)
    stmt = stmt.order_by(WsSprint.created_at.desc())
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all()
    return page.wrap([await sprints.sprint_to_dict(db, s) for s in rows], await _count(db, stmt))


@router.post("/projects/{project_id}/sprints", status_code=201)
async def create_sprint(project_id: str, body: SprintCreate, request: Request, db: AsyncSession = Depends(ready_db),
                        actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    access.require_manage_project(actor, project)
    sprint = await sprints.create_sprint(db, project, actor, body.name, body.goal, body.start_date, body.end_date)
    await write_audit(db, "ws_sprint_created", actor_id=actor.id, target_id=sprint.id, details={"name": sprint.name},
                      request=request)
    await db.commit()
    return await sprints.sprint_to_dict(db, sprint)


@router.patch("/sprints/{sprint_id}")
async def update_sprint(sprint_id: str, body: SprintCreate, db: AsyncSession = Depends(ready_db),
                        actor: User = Depends(require_member)):
    sprint, project = await _load_sprint(db, actor, sprint_id)
    access.require_manage_project(actor, project)
    if sprint.state == "completed":
        raise HTTPException(409, "Completed sprints cannot be edited.")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(sprint, k, v)
    if sprint.start_date and sprint.end_date and ensure_utc(sprint.end_date) <= ensure_utc(sprint.start_date):
        raise HTTPException(422, "Sprint end must be after its start.")
    await db.commit()
    return await sprints.sprint_to_dict(db, sprint)


@router.post("/sprints/{sprint_id}/start")
async def start_sprint(sprint_id: str, request: Request, db: AsyncSession = Depends(ready_db),
                       actor: User = Depends(require_member)):
    sprint, project = await _load_sprint(db, actor, sprint_id)
    access.require_manage_project(actor, project)
    await sprints.start_sprint(db, sprint, actor)
    await write_audit(db, "ws_sprint_started", actor_id=actor.id, target_id=sprint.id,
                      details={"project": project.key, "name": sprint.name}, request=request)
    await db.commit()
    return await sprints.sprint_to_dict(db, sprint)


@router.post("/sprints/{sprint_id}/complete")
async def complete_sprint(sprint_id: str, body: SprintComplete, request: Request, db: AsyncSession = Depends(ready_db),
                          actor: User = Depends(require_member)):
    sprint, project = await _load_sprint(db, actor, sprint_id)
    access.require_manage_project(actor, project)
    result = await sprints.complete_sprint(db, sprint, actor, body.carry_to)
    await write_audit(db, "ws_sprint_completed", actor_id=actor.id, target_id=sprint.id,
                      details={"project": project.key, **result}, request=request)
    await db.commit()
    return {**result, "sprint": await sprints.sprint_to_dict(db, sprint)}


# ── Timeline & calendar ────────────────────────────────────────────────────────

@router.get("/timeline")
async def timeline(project_id: str, page: Page = Depends(), db: AsyncSession = Depends(ready_db),
                   actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    stmt = (select(Task).where(Task.ws_project_id == project.id, Task.issue_type == "Epic", access.issue_visibility(actor))
            .order_by(Task.start_date.asc().nulls_last(), Task.issue_number))
    epics = list((await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all())
    epic_ids = [e.id for e in epics]
    progress: dict[str, dict] = {e: {"total": 0, "done": 0} for e in epic_ids}
    if epic_ids:
        for parent_id, cat, n in (await db.execute(select(Task.parent_id, Task.ws_category, func.count(Task.id))
                                                   .where(Task.parent_id.in_(epic_ids))
                                                   .group_by(Task.parent_id, Task.ws_category))).all():
            progress[parent_id]["total"] += n
            if cat == "done":
                progress[parent_id]["done"] += n
    items = []
    for e in epics:
        start = ensure_utc(e.start_date) or ensure_utc(e.created_at)
        end = ensure_utc(e.deadline) or start + timedelta(days=14)
        items.append({"id": e.id, "key": e.issue_key, "title": e.title, "status": e.ws_status, "category": e.ws_category,
                      "start": start.isoformat(), "end": max(end, start + timedelta(days=1)).isoformat(),
                      "progress": progress[e.id]})
    deps = []
    if epic_ids:
        links = (await db.execute(select(WsIssueLink).where(WsIssueLink.link_type == "blocks",
                                                            WsIssueLink.source_id.in_(epic_ids),
                                                            WsIssueLink.target_id.in_(epic_ids)))).scalars().all()
        deps = [{"from": link.source_id, "to": link.target_id} for link in links]
    return {**page.wrap(items, await _count(db, stmt)), "dependencies": deps}


@router.get("/calendar")
async def calendar(project_id: str, month: str = Query(..., pattern=r"^\d{4}-\d{2}$"), page: Page = Depends(),
                   db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await access.load_project(db, actor, project_id)
    year, mon = int(month[:4]), int(month[5:])
    if not 1 <= mon <= 12:
        raise HTTPException(422, "Invalid month.")
    start = datetime(year, mon, 1, tzinfo=UTC)
    end = datetime(year + (mon == 12), mon % 12 + 1, 1, tzinfo=UTC)
    stmt = (select(Task).where(Task.ws_project_id == project.id, access.issue_visibility(actor),
                               Task.deadline >= start, Task.deadline < end).order_by(Task.deadline, Task.issue_number))
    rows = list((await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all())
    return page.wrap(await issues.summaries(db, rows), await _count(db, stmt))


# ── Saved filters ──────────────────────────────────────────────────────────────

class FilterBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    query: str = Field(..., min_length=1, max_length=jql.MAX_QUERY_LENGTH)
    shared: bool = False


@router.get("/filters")
async def list_filters(page: Page = Depends(), db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    stmt = (select(WsSavedFilter).where(or_(WsSavedFilter.owner_id == actor.id, WsSavedFilter.shared.is_(True)))
            .order_by(WsSavedFilter.name))
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all()
    return page.wrap([{"id": f.id, "name": f.name, "query": f.query, "shared": bool(f.shared),
                       "mine": f.owner_id == actor.id} for f in rows], await _count(db, stmt))


@router.post("/filters", status_code=201)
async def save_filter(body: FilterBody, db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    _compile(body.query, actor)
    f = WsSavedFilter(owner_id=actor.id, name=body.name.strip(), query=body.query.strip(),
                      shared=body.shared and actor.role in _SUPERVISORS)
    db.add(f)
    await db.commit()
    return {"id": f.id, "name": f.name, "query": f.query, "shared": bool(f.shared), "mine": True}


@router.delete("/filters/{filter_id}")
async def delete_filter(filter_id: str, db: AsyncSession = Depends(get_db), actor: User = Depends(require_member)):
    scope.deny_read_only(actor)
    f = await db.get(WsSavedFilter, filter_id)
    if f is None or (f.owner_id != actor.id and not (f.shared and actor.role in scope.ORG_WIDE)):
        raise HTTPException(404, "Filter not found")
    await db.delete(f)
    await db.commit()
    return {"deleted": filter_id}


# ── Reports ────────────────────────────────────────────────────────────────────

async def _report_sprint(db: AsyncSession, actor: User, request: Request, sprint_id: str) -> WsSprint:
    ratelimit.enforce(request, "ws_report", subject=actor.id)
    sprint, _ = await _load_sprint(db, actor, sprint_id)
    return sprint


async def _report_project(db: AsyncSession, actor: User, request: Request, project_id: str) -> WsProject:
    ratelimit.enforce(request, "ws_report", subject=actor.id)
    return await access.load_project(db, actor, project_id)


@router.get("/reports/burndown")
async def report_burndown(sprint_id: str, request: Request, db: AsyncSession = Depends(ready_db),
                          actor: User = Depends(require_member)):
    return await reports.burn_charts(db, await _report_sprint(db, actor, request, sprint_id))


@router.get("/reports/burnup")
async def report_burnup(sprint_id: str, request: Request, db: AsyncSession = Depends(ready_db),
                        actor: User = Depends(require_member)):
    data = await reports.burn_charts(db, await _report_sprint(db, actor, request, sprint_id))
    return {k: data[k] for k in ("sprint_id", "unit", "labels", "completed", "scope")}


@router.get("/reports/velocity")
async def report_velocity(project_id: str, request: Request, limit: int = Query(8, ge=1, le=30),
                          db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    return await reports.velocity(db, (await _report_project(db, actor, request, project_id)).id, limit)


@router.get("/reports/sprint")
async def report_sprint(sprint_id: str, request: Request, db: AsyncSession = Depends(ready_db),
                        actor: User = Depends(require_member)):
    data = await reports.sprint_report(db, await _report_sprint(db, actor, request, sprint_id))
    visible_ids = set((await db.execute(select(Task.id).where(Task.id.in_(
        [x["id"] for k in ("completed", "not_completed", "added_during_sprint", "removed") for x in data[k]]),
        access.issue_visibility(actor)))).scalars().all())
    for k in ("completed", "not_completed", "added_during_sprint", "removed"):
        data[k] = [x for x in data[k] if x["id"] in visible_ids]
    return data


@router.get("/reports/cumulative-flow")
async def report_cfd(project_id: str, request: Request, days: int = Query(30, ge=7, le=180),
                     db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await _report_project(db, actor, request, project_id)
    return await reports.cumulative_flow(db, project.id, access.issue_visibility(actor), days)


@router.get("/reports/cycle-time")
async def report_cycle(project_id: str, request: Request, days: int = Query(90, ge=7, le=365),
                       db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await _report_project(db, actor, request, project_id)
    return await reports.cycle_lead(db, project.id, access.issue_visibility(actor), days)


@router.get("/reports/created-vs-resolved")
async def report_created_resolved(project_id: str, request: Request, days: int = Query(30, ge=7, le=180),
                                  db: AsyncSession = Depends(ready_db), actor: User = Depends(require_member)):
    project = await _report_project(db, actor, request, project_id)
    return await reports.created_vs_resolved(db, project.id, access.issue_visibility(actor), days)


@router.get("/reports/capacity")
async def report_capacity(project_id: str, request: Request, sprint_id: str | None = None,
                          what_if_leave: str = Query("", max_length=2000), db: AsyncSession = Depends(ready_db),
                          actor: User = Depends(require_supervisor_or_auditor)):
    project = await _report_project(db, actor, request, project_id)
    sprint = None
    if sprint_id:
        sprint, _ = await _load_sprint(db, actor, sprint_id)
    else:
        sprint = await _active_sprint(db, project.id)
    ids = [x.strip() for x in what_if_leave.split(",") if x.strip()][:50]
    return await reports.capacity(db, actor, project, sprint, ids)


# ── Export (step-up + rate limit) ──────────────────────────────────────────────

def _csv_safe(value: Any) -> str:
    text = "" if value is None else (", ".join(value) if isinstance(value, list) else str(value))
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/export.csv")
async def export_csv(request: Request, project_id: str | None = None,
                     q: str | None = Query(None, max_length=jql.MAX_QUERY_LENGTH),
                     db: AsyncSession = Depends(ready_db), actor: User = Depends(require_step_up(*_ALL))):
    ratelimit.enforce(request, "export", subject=actor.id)
    where, order = _compile(q, actor)
    stmt = select(Task).where(access.issue_visibility(actor), where)
    if project_id:
        await access.load_project(db, actor, project_id)
        stmt = stmt.where(Task.ws_project_id == project_id)
    rows = list((await db.execute(stmt.order_by(*(order or [Task.issue_number])).limit(5000))).scalars().all())
    items = await issues.summaries(db, rows)
    cols = ("key", "type", "title", "status", "priority", "assignee_name", "reporter_name", "labels", "components",
            "story_points", "due", "created_at", "resolved_at", "carry_forward_count")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(cols)
    for it in items:
        writer.writerow([_csv_safe(it.get(c)) for c in cols])
    await write_audit(db, "ws_issues_exported", actor_id=actor.id, details={"rows": len(items), "query": (q or "")[:200]},
                      request=request)
    await db.commit()
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="workspace-issues.csv"'})


# ── Automation ─────────────────────────────────────────────────────────────────

class RuleBody(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    project_id: str | None = None
    enabled: bool = True
    trigger: str
    trigger_config: dict = Field(default_factory=dict)
    condition: str | None = Field(None, max_length=jql.MAX_QUERY_LENGTH)
    actions: list[dict] = Field(..., min_length=1, max_length=automation.MAX_ACTIONS)


class RulePatch(BaseModel):
    name: str | None = Field(None, min_length=2, max_length=120)
    enabled: bool | None = None
    trigger: str | None = None
    trigger_config: dict | None = None
    condition: str | None = Field(None, max_length=jql.MAX_QUERY_LENGTH)
    actions: list[dict] | None = Field(None, min_length=1, max_length=automation.MAX_ACTIONS)


async def _require_rule_admin(db: AsyncSession, actor: User, project_id: str | None) -> None:
    scope.deny_read_only(actor)
    if project_id:
        access.require_configure_project(actor, await access.load_project(db, actor, project_id))
    elif actor.role not in scope.ORG_WIDE:
        raise HTTPException(403, "Only managers can create rules for every project.")


@router.get("/automation/rules")
async def list_rules(project_id: str | None = None, page: Page = Depends(), db: AsyncSession = Depends(get_db),
                     actor: User = Depends(require_supervisor_or_auditor)):
    stmt = select(WsAutomationRule)
    if project_id:
        await access.load_project(db, actor, project_id)
        stmt = stmt.where(or_(WsAutomationRule.project_id == project_id, WsAutomationRule.project_id.is_(None)))
    elif actor.role == RoleEnum.sub_manager:
        visible = select(WsProject.id).where(access.project_visibility(actor))
        stmt = stmt.where(or_(WsAutomationRule.project_id.is_(None), WsAutomationRule.project_id.in_(visible)))
    stmt = stmt.order_by(WsAutomationRule.created_at.desc())
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all()
    return page.wrap([automation.rule_to_dict(r) for r in rows], await _count(db, stmt))


@router.post("/automation/rules", status_code=201)
async def create_rule(body: RuleBody, request: Request, db: AsyncSession = Depends(get_db),
                      actor: User = Depends(require_roles(*_SUPERVISORS))):
    await _require_rule_admin(db, actor, body.project_id)
    automation.validate_rule(body.trigger, body.trigger_config, body.condition, body.actions)
    rule = WsAutomationRule(project_id=body.project_id, name=body.name.strip(), enabled=body.enabled,
                            trigger=body.trigger, trigger_config=json.dumps(body.trigger_config),
                            condition=(body.condition or "").strip() or None, actions=json.dumps(body.actions),
                            created_by=actor.id)
    db.add(rule)
    await db.flush()
    await write_audit(db, "ws_automation_rule_created", actor_id=actor.id, target_id=rule.id,
                      details={"name": rule.name, "trigger": rule.trigger}, request=request)
    await db.commit()
    return automation.rule_to_dict(rule)


async def _load_rule(db: AsyncSession, actor: User, rule_id: str) -> WsAutomationRule:
    rule = await db.get(WsAutomationRule, rule_id)
    if rule is None or (rule.project_id and not access.can_view_project(actor, await db.get(WsProject, rule.project_id))):
        raise HTTPException(404, "Rule not found")
    await _require_rule_admin(db, actor, rule.project_id)
    return rule


@router.patch("/automation/rules/{rule_id}")
async def update_rule(rule_id: str, body: RulePatch, request: Request, db: AsyncSession = Depends(get_db),
                      actor: User = Depends(require_roles(*_SUPERVISORS))):
    rule = await _load_rule(db, actor, rule_id)
    data = body.model_dump(exclude_unset=True)
    current = automation.rule_to_dict(rule)
    merged = {**current, **{k: v for k, v in data.items() if v is not None}}
    automation.validate_rule(merged["trigger"], merged["trigger_config"], merged["condition"], merged["actions"])
    rule.name, rule.enabled, rule.trigger = merged["name"], bool(merged["enabled"]), merged["trigger"]
    rule.trigger_config = json.dumps(merged["trigger_config"])
    rule.condition = (merged["condition"] or "").strip() or None
    rule.actions = json.dumps(merged["actions"])
    await write_audit(db, "ws_automation_rule_updated", actor_id=actor.id, target_id=rule.id,
                      details={"fields": sorted(data)}, request=request)
    await db.commit()
    return automation.rule_to_dict(rule)


@router.delete("/automation/rules/{rule_id}")
async def delete_rule(rule_id: str, request: Request, db: AsyncSession = Depends(get_db),
                      actor: User = Depends(require_roles(*_SUPERVISORS))):
    rule = await _load_rule(db, actor, rule_id)
    await db.delete(rule)
    await write_audit(db, "ws_automation_rule_deleted", actor_id=actor.id, target_id=rule_id,
                      details={"name": rule.name}, request=request)
    await db.commit()
    return {"deleted": rule_id}


@router.get("/automation/log")
async def automation_log(rule_id: str | None = None, page: Page = Depends(), db: AsyncSession = Depends(get_db),
                         actor: User = Depends(require_supervisor_or_auditor)):
    stmt = select(WsAutomationLog).where(WsAutomationLog.rule_id.is_not(None))
    if rule_id:
        stmt = stmt.where(WsAutomationLog.rule_id == rule_id)
    if actor.role == RoleEnum.sub_manager:
        stmt = stmt.where(or_(WsAutomationLog.task_id.is_(None),
                              WsAutomationLog.task_id.in_(select(Task.id).where(access.issue_visibility(actor)))))
    stmt = stmt.order_by(WsAutomationLog.id.desc())
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).scalars().all()
    keys = dict((await db.execute(select(Task.id, Task.issue_key).where(
        Task.id.in_({r.task_id for r in rows if r.task_id})))).all()) if rows else {}
    names = dict((await db.execute(select(WsAutomationRule.id, WsAutomationRule.name).where(
        WsAutomationRule.id.in_({r.rule_id for r in rows})))).all()) if rows else {}
    return page.wrap([{"id": r.id, "rule_id": r.rule_id, "rule_name": names.get(r.rule_id, "(deleted rule)"),
                       "issue_key": keys.get(r.task_id), "trigger": r.trigger, "status": r.status, "detail": r.detail,
                       "created_at": ensure_utc(r.created_at).isoformat()} for r in rows], await _count(db, stmt))


@router.post("/automation/scan-due")
async def scan_due(request: Request, db: AsyncSession = Depends(ready_db), actor: User = Depends(require_org_manager)):
    ratelimit.enforce(request, "ws_report", subject=actor.id)
    fired = await automation.scan_due_soon(db)
    await db.commit()
    return {"due_soon_events": fired}


# ── Teams notification templates ───────────────────────────────────────────────

class TeamsTemplateBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=160)
    body: str = Field(..., min_length=1, max_length=teams_templates.MAX_LEN)
    enabled: bool = False


class TeamsPreviewBody(BaseModel):
    title: str = Field(..., max_length=160)
    body: str = Field(..., max_length=teams_templates.MAX_LEN)
    issue_id: str | None = None


@router.get("/teams-templates")
async def get_teams_templates(db: AsyncSession = Depends(get_db), actor: User = Depends(require_supervisor_or_auditor)):
    return {"items": await teams_templates.list_templates(db), "webhook_configured": bool(teams_templates.webhook_url()),
            "placeholders": list(teams_templates.PLACEHOLDERS)}


@router.put("/teams-templates/{event}")
async def put_teams_template(event: str, body: TeamsTemplateBody, request: Request, db: AsyncSession = Depends(get_db),
                             actor: User = Depends(require_org_manager)):
    scope.deny_read_only(actor)
    if event not in teams_templates.TEMPLATE_EVENTS:
        raise HTTPException(404, "Unknown event")
    await teams_templates.upsert(db, event, body.title, body.body, body.enabled, actor.id)
    await write_audit(db, "ws_teams_template_updated", actor_id=actor.id, details={"event": event, "enabled": body.enabled},
                      request=request)
    await db.commit()
    return {"items": await teams_templates.list_templates(db)}


@router.post("/teams-templates/preview")
async def preview_teams_template(body: TeamsPreviewBody, db: AsyncSession = Depends(ready_db),
                                 actor: User = Depends(require_supervisor_or_auditor)):
    from app.services.workspace.events import IssueEvent
    task = await access.load_issue(db, actor, body.issue_id) if body.issue_id else None
    values = await teams_templates.event_values(db, IssueEvent("transitioned", task, actor.id))
    return {"title": teams_templates.render(body.title, values), "body": teams_templates.render(body.body, values)}

