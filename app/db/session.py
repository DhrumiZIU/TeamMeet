"""app/db/session.py – async SQLAlchemy engine, session factory & idempotent SQLite column migrations."""
import importlib
import os
import stat
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from app.db.models import Base

DATABASE_URL = os.getenv("VM_DATABASE_URL", "sqlite+aiosqlite:///./data/voicemanager.db")

EXT_MODEL_MODULES = (
    "app.db.models_security",
    "app.db.models_workspace",
    "app.db.models_meetings",
    "app.db.models_people",
)
_EXT_LOADED = []
for _mod in EXT_MODEL_MODULES:
    try:
        _EXT_LOADED.append(importlib.import_module(_mod))
    except ModuleNotFoundError as _e:
        if _e.name != _mod:
            raise


def _sqlite_path(url: str) -> str | None:
    if not url.startswith("sqlite"):
        return None
    path = url.split(":///", 1)[-1]
    return None if path in ("", ":memory:") else path


engine = create_async_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {},
    echo=False,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine, class_=AsyncSession, expire_on_commit=False
)

_SQLITE_MIGRATIONS = {
    "users": [
        ("streak_count", "INTEGER NOT NULL DEFAULT 0"),
        ("longest_streak", "INTEGER NOT NULL DEFAULT 0"),
        ("streak_opt_in", "BOOLEAN NOT NULL DEFAULT 1"),
        ("mood_opt_in", "BOOLEAN NOT NULL DEFAULT 1"),
        ("current_mood", "VARCHAR(32)"),
        ("on_leave", "BOOLEAN NOT NULL DEFAULT 0"),
        ("leave_until", "DATETIME"),
        ("weekly_self_review", "TEXT"),
        ("teams_id", "VARCHAR(255)"),
        ("token_version", "INTEGER NOT NULL DEFAULT 1"),
        ("theme_pref", "VARCHAR(16) NOT NULL DEFAULT 'dark'"),
        ("density_pref", "VARCHAR(16) NOT NULL DEFAULT 'comfortable'"),
        ("must_change_password", "BOOLEAN NOT NULL DEFAULT 0"),
        ("password_changed_at", "DATETIME"),
        ("lockout_count", "INTEGER NOT NULL DEFAULT 0"),
        ("last_failed_login_at", "DATETIME"),
        ("mfa_grace_until", "DATETIME"),
    ],
    "refresh_tokens": [
        ("session_id", "VARCHAR(36)"),
        ("user_agent", "VARCHAR(255)"),
        ("ip_address", "VARCHAR(64)"),
        ("last_used_at", "DATETIME"),
        ("absolute_expires_at", "DATETIME"),
        ("revoked_at", "DATETIME"),
        ("revoke_reason", "VARCHAR(64)"),
        ("mfa_verified", "BOOLEAN DEFAULT 0"),
        ("via_cookie", "BOOLEAN DEFAULT 0"),
        ("step_up_at", "DATETIME"),
    ],
    "audit_log": [
        ("hash_alg", "VARCHAR(16) DEFAULT 'sha256'"),
        ("user_agent", "VARCHAR(255)"),
    ],
    "tasks": [
        ("workflow_state", "VARCHAR(24) NOT NULL DEFAULT 'Sent'"),
        ("checked", "BOOLEAN NOT NULL DEFAULT 0"),
        ("checked_by", "VARCHAR(36)"),
        ("checked_at", "DATETIME"),
        ("scheduled_send_at", "DATETIME"),
        ("issue_note", "TEXT"),
        ("carry_forward_count", "INTEGER NOT NULL DEFAULT 0"),
        ("complexity", "VARCHAR(16) NOT NULL DEFAULT 'Medium'"),
        ("proof_of_work", "TEXT"),
        ("proof_verified_note", "TEXT"),
        ("estimated_hours", "FLOAT NOT NULL DEFAULT 2.0"),
        ("logged_minutes", "FLOAT NOT NULL DEFAULT 0.0"),
        ("depends_on_id", "VARCHAR(36)"),
        ("requires_manager_approval", "BOOLEAN NOT NULL DEFAULT 0"),
        ("manager_approved", "BOOLEAN NOT NULL DEFAULT 1"),
        ("task_code", "VARCHAR(64)"),
    ],
    "meeting_summaries": [
        ("approved_by_employee", "BOOLEAN NOT NULL DEFAULT 1"),
        ("follow_up_questions", "TEXT"),
        ("follow_up_answer", "TEXT"),
        ("manager_comment", "TEXT"),
        ("manager_rating", "INTEGER"),
        ("escalated_to_manager", "BOOLEAN NOT NULL DEFAULT 0"),
        ("escalation_note", "TEXT"),
    ],
}

_SQLITE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit_log (timestamp)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_assignee_status ON tasks (assignee_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_workflow_state ON tasks (workflow_state)",
    "CREATE INDEX IF NOT EXISTS ix_summaries_user_date ON meeting_summaries (user_id, meeting_date)",
    "CREATE INDEX IF NOT EXISTS ix_notifications_user_read ON notifications (user_id, is_read)",
]


def _apply_sqlite_column_migrations(sync_conn) -> None:
    if sync_conn.dialect.name != "sqlite":
        return
    merged: dict[str, list[tuple[str, str]]] = {k: list(v) for k, v in _SQLITE_MIGRATIONS.items()}
    indexes = list(_SQLITE_INDEXES)
    for mod in _EXT_LOADED:
        for table, cols in getattr(mod, "COLUMN_MIGRATIONS", {}).items():
            merged.setdefault(table, []).extend(cols)
        indexes.extend(getattr(mod, "INDEXES", ()))
    for table, cols in merged.items():
        existing = {row[1] for row in sync_conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}
        for col_name, col_def in cols:
            if col_name not in existing:
                sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}"))
                existing.add(col_name)
    for ddl in indexes:
        try:
            sync_conn.execute(text(ddl))
        except Exception:
            pass


async def init_db() -> None:
    """Create all tables and apply safe additive SQLite column upgrades."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_apply_sqlite_column_migrations)
    db_file = _sqlite_path(DATABASE_URL)
    if db_file and os.path.exists(db_file):
        try:
            os.chmod(db_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


async def get_db():
    """FastAPI dependency: yields an async DB session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()
