"""
app/db/models.py
Full SQLAlchemy ORM models for VoiceManager.
All tables that will be used across all phases are defined here.
"""
import hashlib
import uuid
from datetime import datetime, timezone
from enum import Enum as PyEnum

from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Integer,
    LargeBinary, String, Text, Enum, UniqueConstraint, Index
)
from sqlalchemy.orm import DeclarativeBase, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


# ── Enumerations ──────────────────────────────────────────────────────────────

class RoleEnum(str, PyEnum):
    employee    = "employee"
    sub_manager = "sub_manager"
    manager     = "manager"
    admin       = "admin"
    auditor     = "auditor"


class DecisionEnum(str, PyEnum):
    accept          = "ACCEPT"
    step_up         = "STEP_UP"
    reject          = "REJECT"
    unknown_speaker = "UNKNOWN_SPEAKER"


class AttendanceTypeEnum(str, PyEnum):
    checkin  = "checkin"
    checkout = "checkout"


class MethodEnum(str, PyEnum):
    voice  = "voice"
    pin    = "pin"
    totp   = "totp"
    manual = "manual"


# ── Users ─────────────────────────────────────────────────────────────────────

class User(Base):
    __tablename__ = "users"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    username         = Column(String(64), unique=True, nullable=False, index=True)
    email            = Column(String(255), unique=True, nullable=False)
    full_name        = Column(String(255), nullable=False)
    hashed_password  = Column(String(255), nullable=False)
    role             = Column(Enum(RoleEnum), nullable=False, default=RoleEnum.employee)
    department       = Column(String(128), nullable=True)
    teams_id         = Column(String(255), nullable=True)

    # Voice enrollment state
    voice_registered    = Column(Boolean, default=False, nullable=False)
    enrollment_step     = Column(Integer, default=0, nullable=False)  # 0-6
    voice_frozen        = Column(Boolean, default=False, nullable=False)  # admin lock
    last_re_enroll_at   = Column(DateTime(timezone=True), nullable=True)
    re_enroll_due_at    = Column(DateTime(timezone=True), nullable=True)

    # Non-voice alternative
    pin_hash            = Column(String(255), nullable=True)
    totp_secret         = Column(String(255), nullable=True)   # encrypted
    totp_enabled        = Column(Boolean, default=False)
    non_voice_method    = Column(String(32), nullable=True)    # "pin" | "totp" | None

    # Account status
    is_active           = Column(Boolean, default=True, nullable=False)
    failed_login_count  = Column(Integer, default=0, nullable=False)
    locked_until        = Column(DateTime(timezone=True), nullable=True)
    last_login_at       = Column(DateTime(timezone=True), nullable=True)
    token_version       = Column(Integer, default=1, nullable=False)
    created_at          = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at          = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    deactivated_at      = Column(DateTime(timezone=True), nullable=True)

    # TaskMeet Well-being, Streaks, Leave & Review (Opt-In)
    streak_count        = Column(Integer, default=0, nullable=False)
    longest_streak      = Column(Integer, default=0, nullable=False)
    streak_opt_in       = Column(Boolean, default=True, nullable=False)
    mood_opt_in         = Column(Boolean, default=True, nullable=False)
    current_mood        = Column(String(32), nullable=True)
    on_leave            = Column(Boolean, default=False, nullable=False)
    leave_until         = Column(DateTime(timezone=True), nullable=True)
    weekly_self_review  = Column(Text, nullable=True)

    # UI preferences & security lifecycle metadata
    theme_pref           = Column(String(16), default="dark", nullable=False)
    density_pref         = Column(String(16), default="comfortable", nullable=False)
    must_change_password = Column(Boolean, default=False, nullable=False)
    password_changed_at  = Column(DateTime(timezone=True), nullable=True)
    lockout_count        = Column(Integer, default=0, nullable=False)
    last_failed_login_at = Column(DateTime(timezone=True), nullable=True)
    mfa_grace_until      = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    embeddings          = relationship("Embedding",        back_populates="user", cascade="all, delete-orphan")
    consents            = relationship("Consent",          back_populates="user", cascade="all, delete-orphan")
    challenges          = relationship("Challenge",        back_populates="user", cascade="all, delete-orphan")
    attendance_records  = relationship("Attendance",       back_populates="user", foreign_keys="Attendance.user_id")
    refresh_tokens      = relationship("RefreshToken",     back_populates="user", cascade="all, delete-orphan")
    template_history    = relationship("TemplateHistory",  back_populates="user", cascade="all, delete-orphan")
    spoof_events        = relationship("SpoofEvent",       back_populates="user")
    tasks               = relationship("Task",             back_populates="assignee", foreign_keys="Task.assignee_id")
    meeting_summaries   = relationship("MeetingSummary",   back_populates="user")


# ── Voice Embeddings ──────────────────────────────────────────────────────────

class Embedding(Base):
    __tablename__ = "embeddings"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    user_id          = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # Fernet-encrypted numpy array serialised with np.save
    embedding_blob   = Column(LargeBinary, nullable=False)
    model_version    = Column(String(64), nullable=False, default="ecapa-voxceleb-v1")
    device_profile   = Column(String(255), nullable=True)  # JSON string
    sample_index     = Column(Integer, nullable=True)       # which of the 5+1 samples
    is_centroid      = Column(Boolean, default=False)       # True = averaged centroid
    version          = Column(Integer, default=1)           # template version for rollback
    quality_score    = Column(Float, nullable=True)
    created_at       = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    user = relationship("User", back_populates="embeddings")

    __table_args__ = (
        Index("ix_emb_user_centroid", "user_id", "is_centroid"),
    )


# ── Consents ──────────────────────────────────────────────────────────────────

class Consent(Base):
    __tablename__ = "consents"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    user_id          = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    version          = Column(String(16), nullable=False)   # e.g. "1.0"
    given_at         = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    withdrawn_at     = Column(DateTime(timezone=True), nullable=True)
    purpose          = Column(Text, nullable=False)
    ip_address       = Column(String(64), nullable=True)
    user_agent       = Column(Text, nullable=True)

    user = relationship("User", back_populates="consents")


# ── Liveness Challenges ───────────────────────────────────────────────────────

class Challenge(Base):
    __tablename__ = "challenges"

    id           = Column(String(36), primary_key=True, default=new_uuid)
    user_id      = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    phrase       = Column(String(255), nullable=False)
    language     = Column(String(8), default="en")
    created_at   = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at   = Column(DateTime(timezone=True), nullable=False)
    used         = Column(Boolean, default=False)
    used_at      = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="challenges")


# ── Attendance ────────────────────────────────────────────────────────────────

class Attendance(Base):
    __tablename__ = "attendance"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    user_id          = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    type             = Column(Enum(AttendanceTypeEnum), nullable=False)
    timestamp        = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    score            = Column(Float, nullable=True)
    method           = Column(Enum(MethodEnum), default=MethodEnum.voice)
    device_id        = Column(String(255), nullable=True)
    liveness_passed  = Column(Boolean, nullable=True)
    decision         = Column(Enum(DecisionEnum), nullable=True)
    override_by      = Column(String(36), ForeignKey("users.id"), nullable=True)
    override_reason  = Column(Text, nullable=True)
    created_at       = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    user = relationship("User", back_populates="attendance_records", foreign_keys=[user_id])

    __table_args__ = (Index("ix_att_user_ts", "user_id", "timestamp"),)


# ── Audit Log (hash-chained) ──────────────────────────────────────────────────

class AuditLog(Base):
    """
    Each entry stores SHA-256 of the previous entry's hash to form a
    tamper-evident chain. Use GET /audit-log/verify to validate.
    """
    __tablename__ = "audit_log"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    action      = Column(String(128), nullable=False)
    actor_id    = Column(String(36), nullable=True)   # who triggered it
    target_id   = Column(String(36), nullable=True)   # affected user/object
    details     = Column(Text, nullable=True)          # JSON
    ip_address  = Column(String(64), nullable=True)
    timestamp   = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    prev_hash   = Column(String(64), nullable=True)   # hash of previous row
    row_hash    = Column(String(64), nullable=False)  # SHA-256 / HMAC-SHA256 of this row's data
    hash_alg    = Column(String(16), default="sha256", nullable=True)
    user_agent  = Column(String(255), nullable=True)

    @staticmethod
    def compute_hash(action: str, actor_id: str | None, target_id: str | None,
                     details: str | None, timestamp: datetime,
                     prev_hash: str | None) -> str:
        # Normalize to naive UTC microseconds-safe ISO so SQLite read-back matches write
        if timestamp.tzinfo is not None:
            ts_norm = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            ts_norm = timestamp
        raw = f"{action}|{actor_id}|{target_id}|{details}|{ts_norm.isoformat()}|{prev_hash}"
        return hashlib.sha256(raw.encode()).hexdigest()


# ── Misidentification Log ─────────────────────────────────────────────────────

class MisidentificationLog(Base):
    __tablename__ = "misidentification_log"

    id              = Column(String(36), primary_key=True, default=new_uuid)
    submitted_by    = Column(String(36), ForeignKey("users.id"), nullable=True)
    true_user_id    = Column(String(36), nullable=True)
    predicted_id    = Column(String(36), nullable=True)
    score           = Column(Float, nullable=True)
    admin_feedback  = Column(Text, nullable=True)
    created_at      = Column(DateTime(timezone=True), default=utcnow)


# ── Refresh Tokens ────────────────────────────────────────────────────────────

class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    user_id     = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash  = Column(String(64), nullable=False, unique=True)
    device_id   = Column(String(255), nullable=True)
    created_at  = Column(DateTime(timezone=True), default=utcnow)
    expires_at  = Column(DateTime(timezone=True), nullable=False)
    revoked     = Column(Boolean, default=False)
    session_id          = Column(String(36), nullable=True, index=True)
    user_agent          = Column(String(255), nullable=True)
    ip_address          = Column(String(64), nullable=True)
    last_used_at        = Column(DateTime(timezone=True), nullable=True)
    absolute_expires_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at          = Column(DateTime(timezone=True), nullable=True)
    revoke_reason       = Column(String(64), nullable=True)
    mfa_verified        = Column(Boolean, default=False)
    via_cookie          = Column(Boolean, default=False)
    step_up_at          = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="refresh_tokens")


# ── Template History (rollback support) ───────────────────────────────────────

class TemplateHistory(Base):
    __tablename__ = "template_history"

    id              = Column(String(36), primary_key=True, default=new_uuid)
    user_id         = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    version         = Column(Integer, nullable=False)
    centroid_blob   = Column(LargeBinary, nullable=False)
    model_version   = Column(String(64), nullable=False)
    reason          = Column(String(255), nullable=True)
    created_at      = Column(DateTime(timezone=True), default=utcnow)

    user = relationship("User", back_populates="template_history")


# ── Spoof Events ──────────────────────────────────────────────────────────────

class SpoofEvent(Base):
    __tablename__ = "spoof_events"

    id              = Column(String(36), primary_key=True, default=new_uuid)
    user_id         = Column(String(36), ForeignKey("users.id"), nullable=True, index=True)
    spoof_type      = Column(String(64), nullable=False)  # "replay" | "synthetic" | "rule"
    spoof_score     = Column(Float, nullable=True)
    audio_fingerprint = Column(String(64), nullable=True)
    details         = Column(Text, nullable=True)
    created_at      = Column(DateTime(timezone=True), default=utcnow)

    user = relationship("User", back_populates="spoof_events")


# ── Device Profiles ───────────────────────────────────────────────────────────

class DeviceProfile(Base):
    __tablename__ = "device_profiles"

    id                  = Column(String(36), primary_key=True, default=new_uuid)
    fingerprint         = Column(String(255), unique=True, nullable=False, index=True)
    browser             = Column(String(128), nullable=True)
    mic_label           = Column(String(255), nullable=True)
    sample_rate         = Column(Integer, nullable=True)
    similarity_threshold = Column(Float, nullable=True)
    created_at          = Column(DateTime(timezone=True), default=utcnow)
    updated_at          = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ── Settings (key-value store) ────────────────────────────────────────────────

class Setting(Base):
    __tablename__ = "settings"

    key         = Column(String(128), primary_key=True)
    value       = Column(Text, nullable=True)
    updated_at  = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ── Audio Replay Fingerprints ─────────────────────────────────────────────────

class AudioFingerprint(Base):
    __tablename__ = "audio_fingerprints"

    id          = Column(String(36), primary_key=True, default=new_uuid)
    fingerprint = Column(String(64), unique=True, nullable=False, index=True)
    user_id     = Column(String(36), nullable=True)
    created_at  = Column(DateTime(timezone=True), default=utcnow)
    expires_at  = Column(DateTime(timezone=True), nullable=False)


# ── Tasks (Employee Management) ───────────────────────────────────────────────

class Task(Base):
    __tablename__ = "tasks"

    id           = Column(String(36), primary_key=True, default=new_uuid)
    title        = Column(String(255), nullable=False)
    description  = Column(Text, nullable=True)
    project      = Column(String(128), nullable=True)
    assignee_id  = Column(String(36), ForeignKey("users.id"), nullable=True, index=True)
    created_by   = Column(String(36), ForeignKey("users.id"), nullable=True)
    priority     = Column(String(16), default="Medium")  # High / Medium / Low
    status       = Column(String(32), default="Pending")  # Pending / In Progress / Completed
    deadline     = Column(DateTime(timezone=True), nullable=True)
    notes        = Column(Text, nullable=True)
    edited_by    = Column(String(36), ForeignKey("users.id"), nullable=True)
    accepted     = Column(Boolean, default=False)
    broadcast_at = Column(DateTime(timezone=True), nullable=True)
    created_at   = Column(DateTime(timezone=True), default=utcnow)
    updated_at   = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # TaskMeet Module 7 & 4.2 Approval Workflow + Proof + Carry-forward
    workflow_state            = Column(String(24), default="Sent", nullable=False)  # Draft | Edited | Checked | Sent | Accepted | Issue Raised
    checked                   = Column(Boolean, default=False, nullable=False)
    checked_by                = Column(String(36), ForeignKey("users.id"), nullable=True)
    checked_at                = Column(DateTime(timezone=True), nullable=True)
    scheduled_send_at         = Column(DateTime(timezone=True), nullable=True)
    issue_note                = Column(Text, nullable=True)
    carry_forward_count       = Column(Integer, default=0, nullable=False)
    complexity                = Column(String(16), default="Medium", nullable=False)
    proof_of_work             = Column(Text, nullable=True)
    proof_verified_note       = Column(Text, nullable=True)
    estimated_hours           = Column(Float, default=2.0, nullable=False)
    logged_minutes            = Column(Float, default=0.0, nullable=False)
    depends_on_id             = Column(String(36), nullable=True)
    requires_manager_approval = Column(Boolean, default=False, nullable=False)
    manager_approved          = Column(Boolean, default=True, nullable=False)
    task_code                 = Column(String(64), nullable=True)

    # Local Sprint Workspace fields
    ws_project_id      = Column(String(36), nullable=True)
    issue_number       = Column(Integer, nullable=True)
    issue_key          = Column(String(32), nullable=True)
    issue_type         = Column(String(16), default="Task", nullable=True)
    labels             = Column(Text, nullable=True)
    components         = Column(Text, nullable=True)
    story_points       = Column(Integer, nullable=True)
    remaining_hours    = Column(Float, nullable=True)
    parent_id          = Column(String(36), nullable=True)
    sprint_id          = Column(String(36), nullable=True)
    backlog_rank       = Column(Integer, default=0, nullable=True)
    ws_status          = Column(String(64), nullable=True)
    ws_category        = Column(String(16), nullable=True)
    ws_status_legacy   = Column(String(32), nullable=True)
    start_date         = Column(DateTime(timezone=True), nullable=True)
    started_at         = Column(DateTime(timezone=True), nullable=True)
    resolved_at        = Column(DateTime(timezone=True), nullable=True)

    assignee  = relationship("User", back_populates="tasks", foreign_keys=[assignee_id])


# ── Meeting Summaries (from voice updates) ────────────────────────────────────

class MeetingSummary(Base):
    __tablename__ = "meeting_summaries"

    id                 = Column(String(36), primary_key=True, default=new_uuid)
    user_id            = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    meeting_date       = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    source_language    = Column(String(16), default="en")
    transcript         = Column(Text, nullable=True)     # English-translated transcript
    summary            = Column(Text, nullable=True)     # English summary shown to user/manager
    completed_work     = Column(Text, nullable=True)     # JSON list (English)
    pending_work       = Column(Text, nullable=True)     # JSON list (English)
    tomorrow_plan      = Column(Text, nullable=True)     # JSON list (English)
    blockers           = Column(Text, nullable=True)     # JSON list (English)
    speaker_confidence = Column(Float, nullable=True)
    resolution_method  = Column(String(32), default="voice_id")  # voice_id | spoken_name | manual
    model_used         = Column(String(64), nullable=True)
    created_at         = Column(DateTime(timezone=True), default=utcnow)

    # TaskMeet Module 2/3/4/5 review, follow-up, feedback & escalation
    approved_by_employee = Column(Boolean, default=True, nullable=False)
    follow_up_questions  = Column(Text, nullable=True)   # JSON list
    follow_up_answer     = Column(Text, nullable=True)
    manager_comment      = Column(Text, nullable=True)
    manager_rating       = Column(Integer, nullable=True)
    escalated_to_manager = Column(Boolean, default=False, nullable=False)
    escalation_note      = Column(Text, nullable=True)
    meeting_id           = Column(String(36), nullable=True)

    user = relationship("User", back_populates="meeting_summaries")


# ── In-App Notifications (7 PM Standup, Broadcast, Escalations, Reminders) ────

class Notification(Base):
    __tablename__ = "notifications"

    id           = Column(String(36), primary_key=True, default=new_uuid)
    user_id      = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title        = Column(String(200), nullable=False)
    message      = Column(Text, nullable=False)
    category     = Column(String(48), default="general", nullable=False)
    link_section = Column(String(48), nullable=True)
    is_read      = Column(Boolean, default=False, nullable=False)
    created_at   = Column(DateTime(timezone=True), default=utcnow, nullable=False)
