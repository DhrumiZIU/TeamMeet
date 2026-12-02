"""
app/services/workspace/teams_templates.py — configurable Microsoft Teams text templates for issue events.

Placeholders are substituted with a fixed regex (`{key}`, `{title}` …) — never str.format, so a
template cannot reach object attributes. Delivery goes through the existing SSRF-guarded
app.services.teams_webhook.send_teams_message (run in a worker thread).
"""
from __future__ import annotations

import asyncio
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security.crypto import open_secret
from app.db.models import User
from app.db.models_workspace import WsProject, WsSprint, WsTeamsTemplate

PLACEHOLDERS = ("key", "title", "status", "priority", "type", "assignee", "reporter", "actor", "project",
                "sprint", "comment", "changes")
_PH_RE = re.compile(r"\{(" + "|".join(PLACEHOLDERS) + r")\}")
TEMPLATE_EVENTS = ("created", "transitioned", "assigned", "commented", "sprint_started", "sprint_completed", "due_soon")
DEFAULTS = {
    "created": ("New issue {key}", "{actor} created {type} {key}: {title} (priority {priority}, assignee {assignee})."),
    "transitioned": ("{key} → {status}", "{actor} moved {key} \"{title}\" to {status}."),
    "assigned": ("{key} assigned to {assignee}", "{actor} assigned {key} \"{title}\" to {assignee}."),
    "commented": ("New comment on {key}", "{actor} commented on {key}: {comment}"),
    "sprint_started": ("Sprint started: {sprint}", "{actor} started {sprint} in {project}."),
    "sprint_completed": ("Sprint completed: {sprint}", "{actor} completed {sprint} in {project}."),
    "due_soon": ("{key} is due soon", "{key} \"{title}\" ({priority}) is due soon — assignee {assignee}."),
}
MAX_LEN = 1500


def render(template: str, values: dict) -> str:
    """Replace known placeholders; unknown braces are left untouched."""
    return _PH_RE.sub(lambda m: str(values.get(m.group(1), "") or "")[:300], template or "")[:MAX_LEN]


async def event_values(db: AsyncSession, event) -> dict:
    task = event.task
    users: dict[str, User | None] = {}

    async def name(uid: str | None) -> str:
        if not uid:
            return "Automation" if uid is None else "Unassigned"
        if uid not in users:
            users[uid] = await db.get(User, uid)
        return users[uid].full_name if users[uid] else "Unknown"

    pid = task.ws_project_id if task else (event.sprint.project_id if event.sprint else None)
    project = await db.get(WsProject, pid) if pid else None
    sprint = event.sprint or (await db.get(WsSprint, task.sprint_id) if task and task.sprint_id else None)
    return {
        "key": task.issue_key if task else "", "title": task.title if task else "",
        "status": task.ws_status if task else "", "priority": task.priority if task else "",
        "type": task.issue_type if task else "",
        "assignee": (await name(task.assignee_id)) if task and task.assignee_id else "Unassigned",
        "reporter": (await name(task.created_by)) if task and task.created_by else "",
        "actor": await name(event.actor_id), "project": project.name if project else "",
        "sprint": sprint.name if sprint else "", "comment": (event.comment or "")[:280],
        "changes": ", ".join(f"{k}: {v[0]} → {v[1]}" for k, v in (event.changes or {}).items()),
    }


async def list_templates(db: AsyncSession) -> list[dict]:
    rows = {r.event: r for r in (await db.execute(select(WsTeamsTemplate))).scalars().all()}
    out = []
    for ev in TEMPLATE_EVENTS:
        r = rows.get(ev)
        title, body = DEFAULTS[ev]
        out.append({"event": ev, "title": r.title if r else title, "body": r.body if r else body,
                    "enabled": bool(r.enabled) if r else False, "customized": r is not None})
    return out


async def upsert(db: AsyncSession, event: str, title: str, body: str, enabled: bool, actor_id: str) -> WsTeamsTemplate:
    row = (await db.execute(select(WsTeamsTemplate).where(WsTeamsTemplate.event == event))).scalar_one_or_none()
    if row is None:
        row = WsTeamsTemplate(event=event, title=title, body=body)
        db.add(row)
    row.title, row.body, row.enabled, row.updated_by = title[:160], body[:MAX_LEN], bool(enabled), actor_id
    await db.flush()
    return row


def webhook_url() -> str:
    return open_secret((get_config().get("integrations", {}) or {}).get("teams_webhook_url", "")) or ""


async def notify(db: AsyncSession, event) -> bool:
    """Send the event's template to Teams when enabled and a webhook is configured."""
    if event.kind not in TEMPLATE_EVENTS:
        return False
    row = (await db.execute(select(WsTeamsTemplate).where(WsTeamsTemplate.event == event.kind))).scalar_one_or_none()
    if row is None or not row.enabled:
        return False
    url = webhook_url()
    if not url:
        return False
    values = await event_values(db, event)
    from app.services.teams_webhook import send_teams_message
    ok, _ = await asyncio.to_thread(send_teams_message, url, render(row.title, values)[:160], render(row.body, values))
    return ok
