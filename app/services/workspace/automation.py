"""
app/services/workspace/automation.py — local automation rules engine: trigger → condition → actions.

Example rules:
  • when an issue moves to Done and type = Bug → add a comment + notify the reporter
  • when priority is set to Highest → add the project lead / managers as watchers

Loop protection:
  • events caused by an action carry a Chain with depth + 1; beyond `workspace.automation_max_depth`
    (default 3) nothing fires
  • a (rule, issue) pair fires at most once per chain
  • a chain is capped at MAX_EXECUTIONS rule executions
Every evaluation that is blocked, skipped, succeeds or errors is written to ws_automation_log.
"""
from __future__ import annotations

import json
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security.auth import utcnow
from app.db.models import RoleEnum, Task, User
from app.db.models_workspace import WsAutomationLog, WsAutomationRule, WsProject
from app.services.notifications import push_notification
from app.services.workspace import jql
from app.services.workspace.constants import decode_labels, normalize_label
from app.services.workspace.events import IssueEvent
from app.services.workspace.jql_compile import CompileContext, compile_text
from app.services.workspace.teams_templates import event_values, render

TRIGGERS = ("created", "transitioned", "assigned", "field_changed", "sprint_started", "sprint_completed", "due_soon")
ACTIONS = ("set_field", "assign", "add_label", "add_comment", "notify", "transition", "add_watcher")
SET_FIELDS = ("priority", "story_points", "issue_type", "labels", "components", "deadline", "remaining_hours")
NOTIFY_TARGETS = ("reporter", "assignee", "watchers", "lead", "managers")
SPRINT_TRIGGERS = ("sprint_started", "sprint_completed")
MAX_EXECUTIONS = 25
MAX_ACTIONS = 10
MAX_SPRINT_TARGETS = 200


def max_depth() -> int:
    return int((get_config().get("workspace", {}) or {}).get("automation_max_depth", 3))


# ── Validation (used when rules are saved) ─────────────────────────────────────

def validate_rule(trigger: str, trigger_config: dict, condition: str | None, actions: list[dict]) -> None:
    if trigger not in TRIGGERS:
        raise HTTPException(422, f"trigger must be one of {', '.join(TRIGGERS)}.")
    if not isinstance(trigger_config, dict) or any(k not in ("to_status", "from_status", "field", "to")
                                                   for k in trigger_config):
        raise HTTPException(422, "trigger_config may only contain to_status, from_status, field, to.")
    if condition:
        try:
            jql.parse(condition)
        except jql.QueryError as e:
            raise HTTPException(422, {"message": f"Condition: {e.message}", "position": e.position}) from e
    if not 1 <= len(actions) <= MAX_ACTIONS:
        raise HTTPException(422, f"A rule needs 1–{MAX_ACTIONS} actions.")
    for a in actions:
        kind = a.get("type")
        if kind not in ACTIONS:
            raise HTTPException(422, f"Action type must be one of {', '.join(ACTIONS)}.")
        if kind == "set_field" and a.get("field") not in SET_FIELDS:
            raise HTTPException(422, f"set_field supports: {', '.join(SET_FIELDS)}.")
        if kind == "notify" and a.get("to") not in NOTIFY_TARGETS:
            raise HTTPException(422, f"notify.to must be one of {', '.join(NOTIFY_TARGETS)}.")
        if kind == "add_label" and not normalize_label(str(a.get("label") or "")):
            raise HTTPException(422, "add_label needs a valid label.")
        if kind == "add_comment" and not str(a.get("body") or "").strip():
            raise HTTPException(422, "add_comment needs a body.")
        if kind == "transition" and not str(a.get("status") or "").strip():
            raise HTTPException(422, "transition needs a target status.")


# ── Engine ─────────────────────────────────────────────────────────────────────

def _log(db: AsyncSession, rule: WsAutomationRule, task: Task | None, trigger: str, status: str, detail: str) -> None:
    db.add(WsAutomationLog(rule_id=rule.id, task_id=task.id if task else None, trigger=trigger, status=status,
                           detail=detail[:1000]))


def _trigger_matches(rule: WsAutomationRule, event: IssueEvent) -> bool:
    cfg = json.loads(rule.trigger_config or "{}")
    if event.kind == "transitioned":
        old, new = event.changes.get("status", (None, None))
        if cfg.get("to_status") and str(new or "").lower() != str(cfg["to_status"]).lower():
            return False
        if cfg.get("from_status") and str(old or "").lower() != str(cfg["from_status"]).lower():
            return False
    if event.kind == "field_changed":
        fld = cfg.get("field")
        if fld and fld not in event.changes:
            return False
        if fld and cfg.get("to") is not None:
            new = event.changes[fld][1]
            shown = ", ".join(new) if isinstance(new, list) else str(new)
            if shown.lower() != str(cfg["to"]).lower():
                return False
    return True


async def _condition_holds(db: AsyncSession, rule: WsAutomationRule, task: Task) -> bool:
    if not rule.condition:
        return True
    where, _ = compile_text(rule.condition, CompileContext(rule.created_by or "", utcnow()))
    hit = (await db.execute(select(Task.id).where(Task.id == task.id, where))).scalar_one_or_none()
    return hit is not None


async def _targets(db: AsyncSession, event: IssueEvent) -> list[Task]:
    if event.kind in SPRINT_TRIGGERS and event.sprint is not None:
        return list((await db.execute(select(Task).where(Task.sprint_id == event.sprint.id)
                                      .limit(MAX_SPRINT_TARGETS))).scalars().all())
    return [event.task] if event.task is not None else []


async def run(db: AsyncSession, event: IssueEvent) -> int:
    """Evaluate every enabled rule for `event`. Returns the number of rules that executed."""
    if event.kind not in TRIGGERS:
        return 0
    project_id = event.task.ws_project_id if event.task else (event.sprint.project_id if event.sprint else None)
    rules = list((await db.execute(select(WsAutomationRule).where(
        WsAutomationRule.enabled.is_(True), WsAutomationRule.trigger == event.kind,
        or_(WsAutomationRule.project_id.is_(None), WsAutomationRule.project_id == project_id)))).scalars().all())
    if not rules:
        return 0
    executed = 0
    state = event.chain.state
    for rule in rules:
        if not _trigger_matches(rule, event):
            continue
        for task in await _targets(db, event):
            pair = (rule.id, task.id)
            if event.chain.depth >= max_depth() or pair in state.fired or state.executions >= MAX_EXECUTIONS:
                _log(db, rule, task, event.kind, "loop_blocked",
                     f"Stopped at depth {event.chain.depth} (rule already fired in this chain or limit reached).")
                continue
            try:
                if not await _condition_holds(db, rule, task):
                    _log(db, rule, task, event.kind, "skipped", "Condition not met.")
                    continue
            except jql.QueryError as e:
                _log(db, rule, task, event.kind, "error", f"Condition error: {e}")
                continue
            state.fired.add(pair)
            state.executions += 1
            try:
                done = await _perform(db, rule, task, event)
                _log(db, rule, task, event.kind, "ok", "; ".join(done) or "No changes.")
            except HTTPException as e:
                _log(db, rule, task, event.kind, "error", str(e.detail))
            rule.run_count = int(rule.run_count or 0) + 1
            rule.last_run_at = utcnow()
            executed += 1
    await db.flush()
    return executed


# ── Actions ────────────────────────────────────────────────────────────────────

async def _lead_or_managers(db: AsyncSession, task: Task) -> list[str]:
    project = await db.get(WsProject, task.ws_project_id) if task.ws_project_id else None
    if project and project.lead_id:
        return [project.lead_id]
    return list((await db.execute(select(User.id).where(User.role == RoleEnum.manager, User.is_active.is_(True))
                                  .limit(5))).scalars().all())


async def _resolve_user(db: AsyncSession, task: Task, who: str) -> list[str]:
    from app.services.workspace.access import watcher_ids
    if who == "reporter":
        return [task.created_by] if task.created_by else []
    if who == "assignee":
        return [task.assignee_id] if task.assignee_id else []
    if who == "watchers":
        return await watcher_ids(db, task.id)
    if who in ("lead", "manager", "managers"):
        return await _lead_or_managers(db, task)
    user = await db.get(User, who)
    return [user.id] if user and user.is_active else []


async def _perform(db: AsyncSession, rule: WsAutomationRule, task: Task, event: IssueEvent) -> list[str]:
    from app.services.workspace import issues  # local import: issues → events → automation
    chain = event.chain.child()
    done: list[str] = []
    values = await event_values(db, IssueEvent(event.kind, task, None, event.changes, event.sprint))
    for action in json.loads(rule.actions or "[]"):
        kind = action.get("type")
        if kind == "set_field":
            fld, val = action["field"], action.get("value")
            if fld in ("labels", "components") and isinstance(val, str):
                val = [v.strip() for v in val.split(",")]
            await issues.update_fields(db, task, {fld: val}, None, chain=chain)
            done.append(f"set {fld}")
        elif kind == "add_label":
            labels = decode_labels(task.labels) + [str(action["label"])]
            await issues.update_fields(db, task, {"labels": labels}, None, chain=chain)
            done.append(f"label {action['label']}")
        elif kind == "assign":
            who = action.get("user") or "unassigned"
            ids = [] if who == "unassigned" else await _resolve_user(db, task, who)
            await issues.update_fields(db, task, {"assignee_id": ids[0] if ids else None}, None, chain=chain)
            done.append("assigned")
        elif kind == "add_comment":
            await issues.add_comment(db, task, None, render(action["body"], values), chain=chain)
            done.append("commented")
        elif kind == "notify":
            msg = render(action.get("message") or "Rule '{key}' fired.", values)
            for uid in set(await _resolve_user(db, task, action["to"])):
                await push_notification(db, uid, f"Automation: {rule.name}"[:200], msg, category="workspace",
                                        link_section="workspace")
            done.append(f"notified {action['to']}")
        elif kind == "transition":
            note = f"Automation rule '{rule.name}'"
            await issues.transition(db, task, action["status"], None, blocker_note=note, chain=chain, source="automation")
            done.append(f"moved to {action['status']}")
        elif kind == "add_watcher":
            for uid in await _resolve_user(db, task, action.get("user") or "lead"):
                await issues.add_watcher(db, task, uid, None)
            done.append("watchers added")
    return done


def rule_to_dict(rule: WsAutomationRule) -> dict:
    return {"id": rule.id, "project_id": rule.project_id, "name": rule.name, "enabled": bool(rule.enabled),
            "trigger": rule.trigger, "trigger_config": json.loads(rule.trigger_config or "{}"),
            "condition": rule.condition or "", "actions": json.loads(rule.actions or "[]"),
            "run_count": int(rule.run_count or 0),
            "last_run_at": rule.last_run_at.isoformat() if rule.last_run_at else None}


async def scan_due_soon(db: AsyncSession, hours: int | None = None) -> int:
    """Fire `due_soon` once per issue per day for open issues due within the window.
    Integrators may call this from the scheduler loop; the API exposes it for managers."""
    from app.services.workspace.events import dispatch
    hours = hours or int((get_config().get("workspace", {}) or {}).get("due_soon_hours", 24))
    now = utcnow()
    rows = list((await db.execute(select(Task).where(
        Task.deadline.is_not(None), Task.deadline >= now, Task.deadline <= now + timedelta(hours=hours),
        or_(Task.ws_category.is_(None), Task.ws_category != "done")))).scalars().all())
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    fired = 0
    for task in rows:
        seen = (await db.execute(select(WsAutomationLog.id).where(
            WsAutomationLog.task_id == task.id, WsAutomationLog.trigger == "due_soon",
            WsAutomationLog.rule_id.is_(None), WsAutomationLog.created_at >= start_of_day).limit(1))).scalar_one_or_none()
        if seen:
            continue
        db.add(WsAutomationLog(rule_id=None, task_id=task.id, trigger="due_soon", status="ok", detail="due-soon marker"))
        await dispatch(db, IssueEvent("due_soon", task, None))
        fired += 1
    await db.flush()
    return fired
