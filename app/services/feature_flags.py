"""
app/services/feature_flags.py — table-backed feature flags (Zero external issue tracker).
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config, resolve_path

REGISTRY: dict[str, tuple[bool, str, str]] = {
    "ollama_enabled": (False, "ai", "Use a locally running Ollama model for Ask-AI and summaries (offline loopback only)."),
    "aasist_antispoof_enabled": (False, "voice", "Run the optional AASIST ONNX anti-spoofing model in addition to rule-based checks."),
    "teams_notifications": (False, "integrations", "Post task / meeting notifications to the configured Microsoft Teams webhook."),
    "meeting_review_required": (False, "meetings", "Require host review of AI-generated meeting minutes before tasks are published."),
    "mywork_timer": (True, "mywork", "Show the start/stop timer and timesheets on My Work."),
    "leave_self_service": (True, "mywork", "Allow employees to request leave from My Work (approved by their supervisor)."),
}

_CACHE_TTL = 15.0
_lock = threading.Lock()
_cache: dict[str, bool] = {}
_cache_at: float = 0.0


def _db_file() -> Optional[str]:
    from app.db.session import DATABASE_URL, _sqlite_path
    p = _sqlite_path(DATABASE_URL)
    return resolve_path(p) if p else None


def _load_from_sqlite() -> dict[str, bool]:
    path = _db_file()
    if not path:
        return {}
    try:
        ro_uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=1.0)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute("SELECT key, enabled FROM feature_flags").fetchall()
        return {str(k): bool(v) for k, v in rows}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def set_cache(values: dict[str, bool]) -> None:
    global _cache, _cache_at
    with _lock:
        _cache = dict(values)
        _cache_at = time.monotonic()


def invalidate_cache() -> None:
    global _cache_at
    with _lock:
        _cache_at = 0.0


def _db_values() -> dict[str, bool]:
    with _lock:
        fresh = (time.monotonic() - _cache_at) < _CACHE_TTL and _cache_at > 0
        if fresh:
            return dict(_cache)
    vals = _load_from_sqlite()
    set_cache(vals)
    return vals


def is_enabled(flag: str, default: Optional[bool] = None) -> bool:
    try:
        vals = _db_values()
        if flag in vals:
            return bool(vals[flag])
        cfg = (get_config().get("features") or {})
        if flag in cfg:
            return bool(cfg[flag])
    except Exception:
        pass
    if default is not None:
        return bool(default)
    return bool(REGISTRY.get(flag, (False,))[0])


async def list_flags(db: AsyncSession) -> list[dict]:
    """Registry ∪ table rows, with the effective value and source."""
    from app.db.models_people import FeatureFlag
    rows = {r.key: r for r in (await db.execute(select(FeatureFlag))).scalars().all()}
    cfg = (get_config().get("features") or {})
    out = []
    for key in sorted(set(REGISTRY) | set(rows)):
        default, category, desc = REGISTRY.get(key, (False, "custom", ""))
        r = rows.get(key)
        if r is not None:
            enabled, source = bool(r.enabled), "database"
        elif key in cfg:
            enabled, source = bool(cfg[key]), "config"
        else:
            enabled, source = bool(default), "default"
        out.append({
            "key": key,
            "enabled": enabled,
            "source": source,
            "default": bool(default),
            "category": (r.category if r is not None and r.category else category),
            "description": (r.description if r is not None and r.description else desc),
            "updated_by": r.updated_by if r is not None else None,
            "updated_at": r.updated_at.isoformat() if r is not None and r.updated_at else None,
        })
    set_cache({k: bool(v.enabled) for k, v in rows.items()})
    return out


async def set_flag(db: AsyncSession, key: str, enabled: bool, actor_id: Optional[str] = None) -> None:
    """Upsert a flag row."""
    from app.db.models import utcnow
    from app.db.models_people import FeatureFlag
    row = await db.get(FeatureFlag, key)
    default, category, desc = REGISTRY.get(key, (False, "custom", ""))
    if row is None:
        row = FeatureFlag(key=key, enabled=bool(enabled), description=desc, category=category, updated_by=actor_id)
        db.add(row)
    else:
        row.enabled = bool(enabled)
        row.updated_by = actor_id
        row.updated_at = utcnow()
    invalidate_cache()


__all__ = ["REGISTRY", "is_enabled", "is_enabled_async", "list_flags", "set_flag", "invalidate_cache", "set_cache"]


async def is_enabled_async(db: AsyncSession, flag: str, default: Optional[bool] = None) -> bool:
    from app.db.models_people import FeatureFlag
    row = await db.get(FeatureFlag, flag)
    if row is not None:
        return bool(row.enabled)
    cfg = (get_config().get("features") or {})
    if flag in cfg:
        return bool(cfg[flag])
    if default is not None:
        return bool(default)
    return bool(REGISTRY.get(flag, (False,))[0])


async def list_flags(db: AsyncSession) -> list[dict]:
    """Registry ∪ table rows, with the effective value and source."""
    from app.db.models_people import FeatureFlag
    rows = {r.key: r for r in (await db.execute(select(FeatureFlag))).scalars().all()}
    cfg = (get_config().get("features") or {})
    out = []
    for key in sorted(set(REGISTRY) | set(rows)):
        default, category, desc = REGISTRY.get(key, (False, "custom", ""))
        r = rows.get(key)
        if r is not None:
            enabled, source = bool(r.enabled), "database"
        elif key in cfg:
            enabled, source = bool(cfg[key]), "config"
        else:
            enabled, source = bool(default), "default"
        out.append({
            "key": key,
            "enabled": enabled,
            "source": source,
            "default": bool(default),
            "category": (r.category if r is not None and r.category else category),
            "description": (r.description if r is not None and r.description else desc),
            "updated_by": r.updated_by if r is not None else None,
            "updated_at": r.updated_at.isoformat() if r is not None and r.updated_at else None,
        })
    set_cache({k: bool(v.enabled) for k, v in rows.items()})
    return out


async def set_flag(db: AsyncSession, key: str, enabled: bool, actor_id: Optional[str] = None) -> None:
    """Upsert a flag row."""
    from app.db.models import utcnow
    from app.db.models_people import FeatureFlag
    row = await db.get(FeatureFlag, key)
    default, category, desc = REGISTRY.get(key, (False, "custom", ""))
    if row is None:
        row = FeatureFlag(key=key, enabled=bool(enabled), description=desc, category=category, updated_by=actor_id)
        db.add(row)
    else:
        row.enabled = bool(enabled)
        row.updated_by = actor_id
        row.updated_at = utcnow()
    invalidate_cache()


__all__ = ["REGISTRY", "is_enabled", "is_enabled_async", "list_flags", "set_flag", "invalidate_cache", "set_cache"]
