"""
app/db/models_security.py — v2 security & privacy tables (all new; nothing altered).

  login_events      login history for the Security Center (success/failure, IP, UA)
  consent_policies  versioned DPDP consent texts (consent versioning)
  breach_incidents  DPDP breach-incident register
  scheduled_jobs    last-run bookkeeping for background jobs (audit-chain verify, retention, backups)
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text

from app.db.models import Base, new_uuid, utcnow


class LoginEvent(Base):
    __tablename__ = "login_events"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    user_id     = Column(String(36), nullable=True, index=True)       # null when the username is unknown
    success     = Column(Boolean, nullable=False, default=False)
    reason      = Column(String(48), nullable=True)                   # ok | bad_password | locked | mfa_required | mfa_bad | inactive | unknown_user
    ip_address  = Column(String(64), nullable=True)
    user_agent  = Column(String(255), nullable=True)
    created_at  = Column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class ConsentPolicy(Base):
    __tablename__ = "consent_policies"

    version       = Column(String(16), primary_key=True)                # e.g. "1.0", "1.1"
    title         = Column(String(200), nullable=False)
    body          = Column(Text, nullable=False)
    effective_at  = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    is_active     = Column(Boolean, default=False, nullable=False)
    created_by    = Column(String(36), nullable=True)
    created_at    = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class BreachIncident(Base):
    __tablename__ = "breach_incidents"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    title            = Column(String(200), nullable=False)
    description      = Column(Text, nullable=False)
    severity         = Column(String(16), nullable=False, default="medium")   # low | medium | high | critical
    status           = Column(String(16), nullable=False, default="open")     # open | contained | notified | closed
    detected_at      = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    affected_users   = Column(Integer, nullable=True)
    data_categories  = Column(Text, nullable=True)        # JSON list e.g. ["contact", "task data"]
    board_notified_at = Column(DateTime(timezone=True), nullable=True)   # DPDP: Data Protection Board notification
    users_notified_at = Column(DateTime(timezone=True), nullable=True)
    remediation      = Column(Text, nullable=True)
    reported_by      = Column(String(36), nullable=True)
    created_at       = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at       = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ScheduledJob(Base):
    __tablename__ = "scheduled_jobs"

    name        = Column(String(64), primary_key=True)
    last_run_at = Column(DateTime(timezone=True), nullable=True)
    last_status = Column(String(16), nullable=True)      # ok | failed
    last_result = Column(Text, nullable=True)            # JSON


COLUMN_MIGRATIONS: dict = {}
INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_login_events_user_ts ON login_events (user_id, created_at)",
]
