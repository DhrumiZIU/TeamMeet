"""
app/db/models_meetings.py — Phase 4 "Voice AI and meetings" tables (all new; nothing altered).

  meetings                     one recorded / uploaded / pasted meeting (minutes + search text live here)
  meeting_transcript_segments  per-speaker, timestamped, editable transcript turns
  meeting_review_items         human-in-the-loop proposals (task / delegation) with confidence + reasons
  voice_calibration_runs       Voice Lab calibration / evaluation runs (metrics + curves + proposal)

Raw audio is NEVER stored in any of these tables — only text, metrics and decisions.
New nullable columns on `meeting_summaries` are declared on the MeetingSummary model and listed in
COLUMN_MIGRATIONS so existing SQLite databases are upgraded in place.
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, Date, DateTime, Float, Integer, String, Text

from app.db.models import Base, new_uuid, utcnow


class Meeting(Base):
    __tablename__ = "meetings"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    title            = Column(String(200), nullable=False, default="Team meeting")
    host_id          = Column(String(36), nullable=False, index=True)
    department       = Column(String(128), nullable=True)          # host department at creation (scope)
    meeting_date     = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    status           = Column(String(16), default="in_review", nullable=False)   # in_review | finalized
    source           = Column(String(24), default="upload", nullable=False)     # upload | text | live_diarize
    language         = Column(String(16), nullable=True)            # dominant detected language
    asr_model        = Column(String(16), nullable=True)            # tiny | base | small (what actually ran)
    duration_sec     = Column(Float, nullable=True)
    participant_ids  = Column(Text, nullable=True)                  # ",uid1,uid2," (delimited for safe LIKE)
    transcript_text  = Column(Text, nullable=True)                  # flattened "Speaker: text" lines
    minutes_json     = Column(Text, nullable=True)                  # {decisions, action_items, blockers, risks, summary}
    minutes_source   = Column(String(24), default="rule-based", nullable=True)   # rule-based | ollama
    search_text      = Column(Text, nullable=True)                  # lower-cased title + transcript + minutes
    created_at       = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at       = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    finalized_at     = Column(DateTime(timezone=True), nullable=True)
    finalized_by     = Column(String(36), nullable=True)


class MeetingTranscriptSegment(Base):
    __tablename__ = "meeting_transcript_segments"

    id               = Column(String(36), primary_key=True, default=new_uuid)
    meeting_id       = Column(String(36), nullable=False, index=True)
    idx              = Column(Integer, nullable=False, default=0)
    start_sec        = Column(Float, nullable=True)
    end_sec          = Column(Float, nullable=True)
    speaker_id       = Column(String(36), nullable=True)
    speaker_label    = Column(String(128), nullable=False, default="Speaker")
    identified       = Column(Boolean, default=False, nullable=False)
    low_confidence   = Column(Boolean, default=False, nullable=False)
    source_language  = Column(String(16), default="en", nullable=True)
    text             = Column(Text, nullable=False, default="")
    original_text    = Column(Text, nullable=True)                  # machine transcript before human edits
    edited_by        = Column(String(36), nullable=True)
    edited_at        = Column(DateTime(timezone=True), nullable=True)


class MeetingReviewItem(Base):
    __tablename__ = "meeting_review_items"

    id                    = Column(String(36), primary_key=True, default=new_uuid)
    meeting_id            = Column(String(36), nullable=False, index=True)
    kind                  = Column(String(16), default="task", nullable=False)      # task | delegation
    status                = Column(String(16), default="proposed", nullable=False)  # proposed | accepted | rejected | merged
    title                 = Column(String(255), nullable=False)
    description           = Column(Text, nullable=True)
    item_status           = Column(String(24), default="Pending", nullable=False)   # Pending | In Progress | Completed
    owner_id              = Column(String(36), nullable=True, index=True)
    owner_spoken          = Column(String(128), nullable=True)
    speaker_id            = Column(String(36), nullable=True)
    speaker_label         = Column(String(128), nullable=True)
    requires_confirmation = Column(Boolean, default=False, nullable=False)          # delegations must be confirmed
    priority              = Column(String(16), default="Medium", nullable=False)
    due_date              = Column(Date, nullable=True)
    due_phrase            = Column(String(64), nullable=True)
    project               = Column(String(128), nullable=True)
    complexity            = Column(String(16), default="Medium", nullable=False)
    estimated_minutes     = Column(Float, default=60.0, nullable=False)
    confidence            = Column(Float, default=0.5, nullable=False)
    confidence_label      = Column(String(8), default="Medium", nullable=False)     # High | Medium | Low
    confidence_reasons    = Column(Text, nullable=True)                             # JSON list[str]
    source_segment_ids    = Column(Text, nullable=True)                             # JSON list[str]
    source_text           = Column(Text, nullable=True)
    start_sec             = Column(Float, nullable=True)
    duplicate_of_task_id  = Column(String(36), nullable=True)
    duplicate_of_label    = Column(String(64), nullable=True)                       # e.g. "TM-12"
    duplicate_score       = Column(Float, nullable=True)
    merged_into_id        = Column(String(36), nullable=True)
    created_task_id       = Column(String(36), nullable=True)
    llm_suggested         = Column(Boolean, default=False, nullable=False)
    decided_by            = Column(String(36), nullable=True)
    decided_at            = Column(DateTime(timezone=True), nullable=True)
    decision_note         = Column(Text, nullable=True)
    created_at            = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at            = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class VoiceCalibrationRun(Base):
    __tablename__ = "voice_calibration_runs"

    id            = Column(String(36), primary_key=True, default=new_uuid)
    kind          = Column(String(16), default="both", nullable=False)     # calibrate | evaluate | both
    dataset       = Column(String(128), nullable=False)
    status        = Column(String(16), default="running", nullable=False)  # running | done | failed
    started_by    = Column(String(36), nullable=True)
    started_at    = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at   = Column(DateTime(timezone=True), nullable=True)
    result_json   = Column(Text, nullable=True)       # metrics + curves (no audio, no embeddings)
    proposal_json = Column(Text, nullable=True)       # proposed thresholds (never auto-applied)
    error         = Column(Text, nullable=True)


COLUMN_MIGRATIONS = {
    "meeting_summaries": [
        ("meeting_id", "VARCHAR(36)"),
    ],
}

INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_meetings_date ON meetings (meeting_date)",
    "CREATE INDEX IF NOT EXISTS ix_meetings_dept ON meetings (department)",
    "CREATE INDEX IF NOT EXISTS ix_mseg_meeting_idx ON meeting_transcript_segments (meeting_id, idx)",
    "CREATE INDEX IF NOT EXISTS ix_mreview_meeting_status ON meeting_review_items (meeting_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_summaries_meeting ON meeting_summaries (meeting_id)",
    "CREATE INDEX IF NOT EXISTS ix_vcal_started ON voice_calibration_runs (started_at)",
]
