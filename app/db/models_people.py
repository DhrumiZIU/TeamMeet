"""
app/db/models_people.py — Phase 5 "My Work" + admin-ops tables (all new; nothing altered).

  time_entries            start/stop timer + manual time entries (one running timer per user)
  leave_requests          leave requests with supervisor approval
  leave_balances          per-user / per-year / per-type allotment (usage is derived from approved requests)
  holidays                admin-managed holiday calendar (org-wide or per department)
  goals                   objectives (OKRs) with owner + quarter
  key_results             measurable key results of a goal
  notification_prefs      per-user in-app category switches + quiet hours
  deferred_notifications  notifications held back during quiet hours (delivered afterwards)
  focus_pins              "today's top 3" pinned/reordered tasks
  feature_flags           table-backed feature flags (see app/services/feature_flags.py)
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, Date, DateTime, Float, Integer, String, Text, UniqueConstraint

from app.db.models import Base, new_uuid, utcnow


class TimeEntry(Base):
    __tablename__ = "time_entries"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    user_id     = Column(String(36), nullable=False, index=True)
    task_id     = Column(String(36), nullable=True, index=True)
    started_at  = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    ended_at    = Column(DateTime(timezone=True), nullable=True)          # NULL → timer still running
    minutes     = Column(Float, nullable=False, default=0.0)
    note        = Column(String(500), nullable=True)
    source      = Column(String(16), nullable=False, default="timer")     # timer | manual
    synced_to_task = Column(Boolean, nullable=False, default=False)       # minutes added to Task.logged_minutes
    created_at  = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class LeaveRequest(Base):
    __tablename__ = "leave_requests"

    id            = Column(String(36), primary_key=True, default=new_uuid)
    user_id       = Column(String(36), nullable=False, index=True)
    leave_type    = Column(String(16), nullable=False, default="annual")  # annual | sick | casual | comp_off | unpaid
    start_date    = Column(Date, nullable=False)
    end_date      = Column(Date, nullable=False)
    half_day      = Column(Boolean, nullable=False, default=False)
    days          = Column(Float, nullable=False, default=0.0)            # working days (weekends/holidays excluded)
    reason        = Column(String(1000), nullable=True)
    status        = Column(String(16), nullable=False, default="pending") # pending | approved | rejected | cancelled
    approver_id   = Column(String(36), nullable=True)
    decided_at    = Column(DateTime(timezone=True), nullable=True)
    decision_note = Column(String(1000), nullable=True)
    created_at    = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class LeaveBalance(Base):
    __tablename__ = "leave_balances"
    __table_args__ = (UniqueConstraint("user_id", "year", "leave_type", name="ux_leave_balance"),)

    id          = Column(String(36), primary_key=True, default=new_uuid)
    user_id     = Column(String(36), nullable=False, index=True)
    year        = Column(Integer, nullable=False)
    leave_type  = Column(String(16), nullable=False)
    allotted    = Column(Float, nullable=False, default=0.0)
    carried     = Column(Float, nullable=False, default=0.0)
    updated_by  = Column(String(36), nullable=True)
    updated_at  = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class Holiday(Base):
    __tablename__ = "holidays"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    date        = Column(Date, nullable=False, index=True)
    name        = Column(String(120), nullable=False)
    department  = Column(String(128), nullable=True)                      # NULL → org-wide
    optional    = Column(Boolean, nullable=False, default=False)          # optional/restricted holiday
    created_by  = Column(String(36), nullable=True)
    created_at  = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class Goal(Base):
    __tablename__ = "goals"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    owner_id    = Column(String(36), nullable=False, index=True)
    title       = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    quarter     = Column(String(8), nullable=False)                       # e.g. 2026-Q4
    status      = Column(String(16), nullable=False, default="on_track")  # on_track | at_risk | off_track | done
    created_by  = Column(String(36), nullable=True)
    created_at  = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at  = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class KeyResult(Base):
    __tablename__ = "key_results"

    id            = Column(String(36), primary_key=True, default=new_uuid)
    goal_id       = Column(String(36), nullable=False, index=True)
    title         = Column(String(200), nullable=False)
    start_value   = Column(Float, nullable=False, default=0.0)
    target_value  = Column(Float, nullable=False, default=100.0)
    current_value = Column(Float, nullable=False, default=0.0)
    unit          = Column(String(24), nullable=True)
    position      = Column(Integer, nullable=False, default=0)
    updated_at    = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class NotificationPref(Base):
    __tablename__ = "notification_prefs"

    user_id        = Column(String(36), primary_key=True)
    categories     = Column(Text, nullable=True)                # JSON {category: bool}; missing → enabled
    quiet_enabled  = Column(Boolean, nullable=False, default=False)
    quiet_start    = Column(String(5), nullable=False, default="22:00")   # HH:MM local
    quiet_end      = Column(String(5), nullable=False, default="07:00")
    tz_offset_minutes = Column(Integer, nullable=True)          # minutes EAST of UTC; NULL → server local time
    updated_at     = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class DeferredNotification(Base):
    __tablename__ = "deferred_notifications"

    id            = Column(String(36), primary_key=True, default=new_uuid)
    user_id       = Column(String(36), nullable=False, index=True)
    title         = Column(String(200), nullable=False)
    message       = Column(Text, nullable=False)
    category      = Column(String(48), nullable=False, default="general")
    link_section  = Column(String(48), nullable=True)
    deliver_after = Column(DateTime(timezone=True), nullable=False)
    created_at    = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class FocusPin(Base):
    __tablename__ = "focus_pins"
    __table_args__ = (UniqueConstraint("user_id", "pin_date", "task_id", name="ux_focus_pin"),)

    id        = Column(String(36), primary_key=True, default=new_uuid)
    user_id   = Column(String(36), nullable=False, index=True)
    task_id   = Column(String(36), nullable=False)
    pin_date  = Column(Date, nullable=False)
    position  = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class FeatureFlag(Base):
    __tablename__ = "feature_flags"

    key         = Column(String(64), primary_key=True)
    enabled     = Column(Boolean, nullable=False, default=False)
    description = Column(String(500), nullable=True)
    category    = Column(String(32), nullable=True)
    updated_by  = Column(String(36), nullable=True)
    updated_at  = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


COLUMN_MIGRATIONS: dict = {}
INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_time_entries_user_start ON time_entries (user_id, started_at)",
    # At most ONE running timer per user (partial unique index; SQLite ≥ 3.8).
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_time_entries_running ON time_entries (user_id) WHERE ended_at IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_leave_requests_user_dates ON leave_requests (user_id, start_date, end_date)",
    "CREATE INDEX IF NOT EXISTS ix_leave_requests_status ON leave_requests (status)",
    "CREATE INDEX IF NOT EXISTS ix_key_results_goal ON key_results (goal_id, position)",
    "CREATE INDEX IF NOT EXISTS ix_goals_owner_quarter ON goals (owner_id, quarter)",
    "CREATE INDEX IF NOT EXISTS ix_focus_pins_user_date ON focus_pins (user_id, pin_date, position)",
    "CREATE INDEX IF NOT EXISTS ix_deferred_notif_user_due ON deferred_notifications (user_id, deliver_after)",
]
