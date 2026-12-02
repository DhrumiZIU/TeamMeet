"""
app/services/workspace/templates.py — workspace extras for POST /tasks/from-template (additive).

The legacy endpoint keeps its request/response shape; when a caller passes any of the optional
fields (issue_type, labels, components, story_points, ws_project_id) the new task is filed into that
workspace project with a key right away instead of waiting for the lazy back-fill.
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Task, User
from app.services.workspace import access, activity, projects
from app.services.workspace.constants import ISSUE_TYPES, canonical_type, decode_labels, encode_labels

# Default issue types for the legacy template keys (used only when the caller asks for workspace extras).
TEMPLATE_TYPES = {"qa_cycle": "Task", "weekly_report": "Task", "security_audit": "Task"}


def wants_extras(body) -> bool:
    return any(getattr(body, f, None) not in (None, [], "") for f in
               ("issue_type", "labels", "components", "story_points", "ws_project_id"))


async def apply_template_extras(db: AsyncSession, actor: User, task: Task, body) -> dict:
    """Validate and apply the optional workspace fields; returns keys to merge into the response."""
    issue_type = canonical_type(body.issue_type or TEMPLATE_TYPES.get(body.template_key, "Task"))
    if not issue_type or issue_type == "Sub-task":
        raise HTTPException(422, f"issue_type must be one of {', '.join(t for t in ISSUE_TYPES if t != 'Sub-task')}.")
    if body.story_points is not None and not 0 <= float(body.story_points) <= 1000:
        raise HTTPException(422, "story_points must be between 0 and 1000.")
    project = (await access.load_project(db, actor, body.ws_project_id) if body.ws_project_id
               else await projects.ensure_default_project(db))
    task.issue_type = issue_type
    task.labels = encode_labels(body.labels)
    task.components = encode_labels(body.components)
    task.story_points = body.story_points
    await projects.assign_key(db, task, project)
    wf = await projects.get_workflow(db, project.id)
    projects.apply_status(task, wf.for_legacy(task))
    await db.flush()
    activity.record(db, task.id, actor.id, None, None, task.issue_key, kind="create",
                    meta={"to_cat": task.ws_category, "template": body.template_key})
    return {"issue_key": task.issue_key, "issue_type": task.issue_type, "labels": decode_labels(task.labels),
            "components": decode_labels(task.components), "story_points": task.story_points,
            "ws_project_id": task.ws_project_id, "ws_status": task.ws_status}
