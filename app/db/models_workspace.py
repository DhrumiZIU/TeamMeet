"""
app/db/models_workspace.py — Local Sprint & Project Workspace tables (Zero external issue tracker).
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text

from app.db.models import Base, new_uuid, utcnow


class WsProject(Base):
    __tablename__ = "ws_projects"

    id                     = Column(String(36), primary_key=True, default=new_uuid)
    key                    = Column(String(10), unique=True, nullable=False, index=True)
    name                   = Column(String(120), nullable=False)
    description            = Column(Text, nullable=True)
    lead_id                = Column(String(36), nullable=True)
    department             = Column(String(128), nullable=True)
    next_number            = Column(Integer, default=0, nullable=False)
    is_default             = Column(Boolean, default=False, nullable=False)
    wip_mode               = Column(String(8), default="warn", nullable=False)
    require_proof_for_done = Column(Boolean, default=False, nullable=False)
    archived               = Column(Boolean, default=False, nullable=False)
    created_by             = Column(String(36), nullable=True)
    created_at             = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsWorkflowStatus(Base):
    __tablename__ = "ws_workflow_statuses"

    id            = Column(String(36), primary_key=True, default=new_uuid)
    project_id    = Column(String(36), nullable=False, index=True)
    name          = Column(String(64), nullable=False)
    category      = Column(String(16), nullable=False, default="todo")
    legacy_status = Column(String(32), nullable=False, default="Pending")
    position      = Column(Integer, nullable=False, default=0)
    wip_limit     = Column(Integer, nullable=True)


class WsWorkflowTransition(Base):
    __tablename__ = "ws_workflow_transitions"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    project_id  = Column(String(36), nullable=False, index=True)
    from_status = Column(String(64), nullable=True)
    to_status   = Column(String(64), nullable=False)


class WsSprint(Base):
    __tablename__ = "ws_sprints"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    project_id       = Column(String(36), nullable=False, index=True)
    name             = Column(String(120), nullable=False)
    goal             = Column(Text, nullable=True)
    state            = Column(String(12), nullable=False, default="planned")
    start_date       = Column(DateTime(timezone=True), nullable=True)
    end_date         = Column(DateTime(timezone=True), nullable=True)
    started_at       = Column(DateTime(timezone=True), nullable=True)
    completed_at     = Column(DateTime(timezone=True), nullable=True)
    start_snapshot   = Column(Text, nullable=True)
    end_snapshot     = Column(Text, nullable=True)
    created_by       = Column(String(36), nullable=True)
    created_at       = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsIssueLink(Base):
    __tablename__ = "ws_issue_links"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    source_id   = Column(String(36), nullable=False, index=True)
    target_id   = Column(String(36), nullable=False, index=True)
    link_type   = Column(String(16), nullable=False)
    created_by  = Column(String(36), nullable=True)
    created_at  = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsWatcher(Base):
    __tablename__ = "ws_watchers"

    task_id    = Column(String(36), primary_key=True)
    user_id    = Column(String(36), primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsComment(Base):
    __tablename__ = "ws_comments"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    task_id    = Column(String(36), nullable=False, index=True)
    author_id  = Column(String(36), nullable=True)
    body       = Column(Text, nullable=False)
    mentions   = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    edited_at  = Column(DateTime(timezone=True), nullable=True)


class WsAttachment(Base):
    __tablename__ = "ws_attachments"

    id            = Column(String(36), primary_key=True, default=new_uuid)
    task_id       = Column(String(36), nullable=False, index=True)
    comment_id    = Column(String(36), nullable=True)
    uploader_id   = Column(String(36), nullable=True)
    stored_name   = Column(String(64), nullable=False)
    original_name = Column(String(160), nullable=False)
    size          = Column(Integer, nullable=False, default=0)
    sha256        = Column(String(64), nullable=True)
    kind          = Column(String(16), nullable=True)
    created_at    = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsActivity(Base):
    __tablename__ = "ws_activity"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    task_id    = Column(String(36), nullable=False)
    actor_id   = Column(String(36), nullable=True)
    kind       = Column(String(16), nullable=False, default="field")
    field      = Column(String(32), nullable=True)
    old_value  = Column(Text, nullable=True)
    new_value  = Column(Text, nullable=True)
    meta       = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsSavedFilter(Base):
    __tablename__ = "ws_saved_filters"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    owner_id   = Column(String(36), nullable=False, index=True)
    name       = Column(String(120), nullable=False)
    query      = Column(Text, nullable=False)
    shared     = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsAutomationRule(Base):
    __tablename__ = "ws_automation_rules"

    id             = Column(String(36), primary_key=True, default=new_uuid)
    project_id     = Column(String(36), nullable=True, index=True)
    name           = Column(String(120), nullable=False)
    enabled        = Column(Boolean, default=True, nullable=False)
    trigger        = Column(String(24), nullable=False)
    trigger_config = Column(Text, nullable=True)
    condition      = Column(Text, nullable=True)
    actions        = Column(Text, nullable=False)
    run_count      = Column(Integer, default=0, nullable=False)
    last_run_at    = Column(DateTime(timezone=True), nullable=True)
    created_by     = Column(String(36), nullable=True)
    created_at     = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsAutomationLog(Base):
    __tablename__ = "ws_automation_log"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    rule_id    = Column(String(36), nullable=True, index=True)
    task_id    = Column(String(36), nullable=True)
    trigger    = Column(String(24), nullable=False)
    status     = Column(String(16), nullable=False)
    detail     = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class WsDeletedIssue(Base):
    __tablename__ = "ws_deleted_issues"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    task_id    = Column(String(36), nullable=False, index=True)
    payload    = Column(Text, nullable=False)
    deleted_by = Column(String(36), nullable=True)
    deleted_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    restored   = Column(Boolean, default=False, nullable=False)


class WsTeamsTemplate(Base):
    __tablename__ = "ws_teams_templates"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    event      = Column(String(24), unique=True, nullable=False)
    title      = Column(String(160), nullable=False)
    body       = Column(Text, nullable=False)
    enabled    = Column(Boolean, default=False, nullable=False)
    updated_by = Column(String(36), nullable=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


COLUMN_MIGRATIONS = {
    "tasks": [
        ("ws_project_id", "VARCHAR(36)"),
        ("issue_number", "INTEGER"),
        ("issue_key", "VARCHAR(32)"),
        ("issue_type", "VARCHAR(16) DEFAULT 'Task'"),
        ("labels", "TEXT"),
        ("components", "TEXT"),
        ("story_points", "INTEGER"),
        ("remaining_hours", "FLOAT"),
        ("parent_id", "VARCHAR(36)"),
        ("sprint_id", "VARCHAR(36)"),
        ("backlog_rank", "INTEGER DEFAULT 0"),
        ("ws_status", "VARCHAR(64)"),
        ("ws_category", "VARCHAR(16)"),
        ("ws_status_legacy", "VARCHAR(32)"),
        ("start_date", "DATETIME"),
        ("started_at", "DATETIME"),
        ("resolved_at", "DATETIME"),
    ],
}

INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_ws_tasks_key ON tasks (issue_key) WHERE issue_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_ws_tasks_proj_status ON tasks (ws_project_id, ws_status)",
    "CREATE INDEX IF NOT EXISTS ix_ws_tasks_sprint ON tasks (sprint_id, backlog_rank)",
    "CREATE INDEX IF NOT EXISTS ix_ws_tasks_parent ON tasks (parent_id)",
    "CREATE INDEX IF NOT EXISTS ix_ws_activity_task_ts ON ws_activity (task_id, created_at)",
]
