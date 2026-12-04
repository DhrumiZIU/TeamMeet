"""
Admin-managed ASR settings stored in the existing key/value `settings` table (never config.json):

  meetings.asr_model     one of whisper_service.ASR_MODEL_CHOICES, or "" → config asr.whisper_model
  meetings.vocab_extra   JSON list of admin-editable extra terms
  meetings.llm_enabled   "1" | "0" | ""                       ("" → config meetings.ollama_enabled, default off)

The effective vocabulary = active team member names + project names/keys + extra terms.
"""
from __future__ import annotations

import contextlib
import json
import re
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.db.models import RoleEnum, Setting, Task, User
from app.services import whisper_service

KEY_MODEL = "meetings.asr_model"
KEY_VOCAB = "meetings.vocab_extra"
KEY_LLM = "meetings.llm_enabled"

MAX_EXTRA_TERMS = 200
_TERM_RE = re.compile(r"^[\w .&+#/-]{2,48}$", re.UNICODE)


def meetings_cfg() -> dict:
    return get_config().get("meetings", {}) or {}


async def _get(db: AsyncSession, key: str) -> Optional[str]:
    row = await db.get(Setting, key)
    return row.value if row else None


async def _set(db: AsyncSession, key: str, value: Optional[str]) -> None:
    row = await db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def clean_terms(terms) -> List[str]:
    out, seen = [], set()
    for t in terms or []:
        t = re.sub(r"\s+", " ", str(t or "")).strip()
        if not t or not _TERM_RE.match(t) or t.lower() in seen:
            continue
        seen.add(t.lower())
        out.append(t)
        if len(out) >= MAX_EXTRA_TERMS:
            break
    return out


async def get_admin_settings(db: AsyncSession) -> dict:
    model = (await _get(db, KEY_MODEL)) or ""
    try:
        extra = clean_terms(json.loads((await _get(db, KEY_VOCAB)) or "[]"))
    except ValueError:
        extra = []
    llm_raw = await _get(db, KEY_LLM)
    return {
        "asr_model": model if model in whisper_service.ASR_MODEL_CHOICES else "",
        "extra_terms": extra,
        "llm_override": None if llm_raw in (None, "") else llm_raw == "1",
    }


async def save_admin_settings(db: AsyncSession, asr_model: Optional[str] = None, extra_terms=None,
                              llm_enabled: Optional[bool] = None) -> dict:
    changed = {}
    if asr_model is not None:
        val = asr_model if asr_model in whisper_service.ASR_MODEL_CHOICES else ""
        await _set(db, KEY_MODEL, val)
        changed["asr_model"] = val or "(config default)"
    if extra_terms is not None:
        terms = clean_terms(extra_terms)
        await _set(db, KEY_VOCAB, json.dumps(terms))
        changed["extra_terms_count"] = len(terms)
    if llm_enabled is not None:
        await _set(db, KEY_LLM, "1" if llm_enabled else "0")
        changed["llm_enabled"] = bool(llm_enabled)
    return changed


def llm_enabled_effective(admin: dict) -> bool:
    if admin.get("llm_override") is not None:
        return bool(admin["llm_override"])
    return bool(meetings_cfg().get("ollama_enabled", False))


def expand_name_variants(full_name: str) -> List[str]:
    """Name forms worth giving Whisper as hotwords.

    People are addressed by first name in a stand-up ("assign it to Dhrumi"), and the stored name is
    often ALL CAPS, which is a weak hotword — "DHRUMI KHATRI" still came back as "Drumi". So each
    name contributes its title-cased full form plus each title-cased part, which is what Whisper
    actually has to match against the spoken audio.
    """
    raw = (full_name or "").strip()
    if not raw:
        return []
    titled = " ".join(w.capitalize() if w.isupper() or w.islower() else w for w in raw.split())
    out = [titled]
    for part in titled.split():
        # "Daniel Speaker" and "Samantha Host" must not contribute "Speaker" / "Host" on their own:
        # nobody is addressed by those, and boosting an ordinary English word as a proper noun
        # distorts the decode of the sentences that genuinely use it.
        if len(part) >= 3 and part not in out and part.lower() not in whisper_service._GENERIC_HOTWORDS:
            out.append(part)
    return out


async def team_and_project_terms(db: AsyncSession) -> dict:
    users = (await db.execute(select(User.full_name).where(User.is_active == True,  # noqa: E712
                                                           User.role != RoleEnum.auditor))).scalars().all()
    names: List[str] = []
    for n in sorted({n.strip() for n in users if n and n.strip()}):
        for variant in expand_name_variants(n):
            if variant not in names:
                names.append(variant)
    projects = set()
    for p in (await db.execute(select(Task.project).distinct().limit(200))).scalars().all():
        if p and p.strip() and p.strip() not in ("General", "Voice Update", "Voice Command"):
            projects.add(p.strip())
    keys = set()
    try:  # Phase 3 workspace projects (optional — table may not exist on old databases)
        from app.db.models_workspace import WsProject
        for k, n in (await db.execute(select(WsProject.key, WsProject.name).where(WsProject.archived == False)  # noqa: E712
                                      .limit(200))).all():
            if k:
                keys.add(k)
            if n:
                projects.add(n)
    except Exception:  # pragma: no cover - workspace module absent
        pass
    return {"team_names": names, "project_names": sorted(projects), "project_keys": sorted(keys)}


async def effective_vocabulary(db: AsyncSession, admin: Optional[dict] = None) -> List[str]:
    admin = admin or await get_admin_settings(db)
    tp = await team_and_project_terms(db)
    return whisper_service._clean_vocab(tp["team_names"] + tp["project_keys"] + tp["project_names"] + admin["extra_terms"])


async def refresh_runtime(db: AsyncSession) -> dict:
    """Load the admin's model selection into this process (the vocabulary is applied per request)."""
    admin = await get_admin_settings(db)
    whisper_service.set_runtime_asr(admin["asr_model"] or None, None)
    return admin


async def asr_request_context(db: AsyncSession, model_override: Optional[str] = None, include_vocab: bool = True):
    """Context manager for one transcription request: model override → admin model → config default."""
    try:
        admin = await refresh_runtime(db)
    except Exception:  # settings table unavailable → plain config behaviour
        return contextlib.nullcontext()
    model = model_override if model_override in whisper_service.ASR_MODEL_CHOICES else (admin["asr_model"] or None)
    vocab = await effective_vocabulary(db, admin) if include_vocab else None
    if model is None and vocab is None:
        return contextlib.nullcontext()
    return whisper_service.asr_context(model, vocab)
