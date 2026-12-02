"""
app/api/admin_ops.py
Ported v2 Operations APIs for Security Center + Admin Operations (strictly local):
  - System Health Diagnostics: GET  /admin/ops/health
  - Feature Flags & Toggles:   GET  /admin/ops/flags, PATCH /admin/ops/flags/{key}
  - Encrypted Local Backups:   GET/POST /admin/ops/backups, verify, download, restore (staging), restores
  - Holiday Calendar:          GET/POST/PATCH/DELETE /admin/ops/holidays
  - Leave Balances:            GET/PUT /admin/ops/leave-balances/{user_id}
  - Security Session Ops:      GET /admin/ops/sessions, POST /admin/ops/users/{id}/unlock, force-logout
  - Audit Trail Export:        GET /admin/ops/audit-export
  - DPDP Data-Subject Export:  GET /admin/ops/dsr/{user_id}/export
  - Whisper ASR Diagnostics:   GET /admin/ops/asr
"""
from __future__ import annotations

import csv
import io
import json
import os
import platform
import shutil
import sys
from datetime import date, datetime, timezone
from importlib import metadata
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import BASE_DIR, get_config, resolve_path
from app.core.security import ratelimit
from app.core.security.audit import write_audit
from app.core.security.auth import (
    ensure_utc,
    get_current_user,
    require_admin,
    require_roles,
    require_step_up,
    utcnow,
)
from app.core.security.scope import deny_read_only
from app.db.models import Attendance, AuditLog, Consent, Embedding, Notification, RefreshToken, RoleEnum, Task, User
from app.db.models_people import Goal, Holiday, KeyResult, LeaveBalance, LeaveRequest, TimeEntry
from app.db.models_security import ScheduledJob
from app.db.session import DATABASE_URL, _sqlite_path, get_db
from app.services import feature_flags, whisper_service
from app.services.people.leave import LEAVE_TYPES, balances

router = APIRouter(prefix="/admin/ops", tags=["admin-ops"])

require_ops_viewer = require_roles(RoleEnum.admin, RoleEnum.auditor)
require_ops_admin = require_roles(RoleEnum.admin)
require_ops_stepup = require_step_up(RoleEnum.admin)

LIVE_SETTING_TOGGLES = [
    ("live", "interrupt_alert_enabled", "interrupt_alert_enabled", "Flo interrupt alert during live stand-ups"),
    ("live", "ok_taskmeet_wake_enabled", "ok_taskmeet_wake_enabled", "\"OK TaskMeet\" wake word"),
    ("antispoof", "enabled", "antispoof_enabled", "Rule-based anti-spoofing checks"),
    ("matching", "asnorm_enabled", "asnorm_enabled", "AS-Norm score normalisation"),
    ("drift", "adaptation_enabled", "adaptation_enabled", "Voice drift adaptation (EMA)"),
    ("asr", "translate_non_english_to_english", "translate_non_english_to_english", "Translate Hindi/Gujarati to English"),
]


def _rate(request: Request, name: str, subject: str, default: str) -> None:
    spec = (get_config().get("rate_limits", {}) or {}).get(name, default)
    count, _, per = str(spec).partition("/")
    window = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}.get(per.strip() or "minute", 60)
    ok, retry = ratelimit.hit(f"{name}:{subject}", int(count), float(window))
    if not ok:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down and try again shortly.",
            headers={"Retry-After": str(int(retry) + 1)},
        )


def _iso(dt) -> Optional[str]:
    return ensure_utc(dt).isoformat() if dt else None


def _pdate(v: str) -> date:
    try:
        return date.fromisoformat((v or "")[:10])
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Invalid date (expected YYYY-MM-DD)")


def _holiday_dict(h: Holiday) -> dict:
    return {
        "id": h.id,
        "date": h.date.isoformat(),
        "name": h.name,
        "department": h.department,
        "optional": bool(h.optional),
    }


class HolidayIn(BaseModel):
    date: str
    name: str = Field(min_length=2, max_length=120)
    department: Optional[str] = Field(None, max_length=128)
    optional: bool = False


class HolidayPatch(BaseModel):
    date: Optional[str] = None
    name: Optional[str] = Field(None, min_length=2, max_length=120)
    department: Optional[str] = Field(None, max_length=128)
    optional: Optional[bool] = None


# ── System Health Diagnostics ────────────────────────────────────────────────

def _dir_info(path: str) -> dict:
    files, size = 0, 0
    if os.path.isdir(path):
        for root, _, names in os.walk(path):
            for n in names:
                try:
                    size += os.path.getsize(os.path.join(root, n))
                    files += 1
                except OSError:
                    pass
    return {"present": files > 0, "files": files, "size_bytes": size}


def _pkg_version(name: str) -> Optional[str]:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def _models_health() -> dict:
    cfg = get_config()
    stats = {}
    mod = sys.modules.get("app.core.embedding.model_loader")
    if mod is not None:
        stats = dict(getattr(mod, "_model_load_stats", {}) or {})
    sb_dir = resolve_path(cfg.get("embedding", {}).get("cache_dir", "data/models/speechbrain"))
    sb = _dir_info(os.path.join(sb_dir, "ecapa"))
    sb.update({
        "model": cfg.get("embedding", {}).get("primary_model"),
        "loaded": bool(stats.get("ecapa_loaded")),
        "load_ms": stats.get("ecapa_load_ms"),
        "path": os.path.relpath(os.path.join(sb_dir, "ecapa"), BASE_DIR),
    })
    wh_dir = resolve_path("data/models/whisper")
    wh = _dir_info(wh_dir)
    wh.update({
        "model": cfg.get("asr", {}).get("whisper_model"),
        "loaded": bool(stats.get("whisper_loaded")),
        "load_ms": stats.get("whisper_load_ms"),
        "path": "data/models/whisper",
    })
    silero = {"present": False, "files": 0, "size_bytes": 0, "loaded": False, "path": None, "model": "silero-vad"}
    try:
        import importlib.util
        spec = importlib.util.find_spec("silero_vad")
        if spec and spec.submodule_search_locations:
            data_dir = os.path.join(list(spec.submodule_search_locations)[0], "data")
            info = _dir_info(data_dir)
            silero.update({
                "present": info["present"],
                "files": info["files"],
                "size_bytes": info["size_bytes"],
                "path": "site-packages/silero_vad/data",
            })
    except (ImportError, ValueError):
        pass
    vad = sys.modules.get("app.core.audio.vad")
    silero["loaded"] = bool(vad is not None and getattr(vad, "_vad_model", None) is not None)
    aasist_path = resolve_path("data/models/aasist.onnx")
    aasist = {
        "present": os.path.isfile(aasist_path),
        "path": "data/models/aasist.onnx",
        "size_bytes": os.path.getsize(aasist_path) if os.path.isfile(aasist_path) else 0,
        "flag_enabled": feature_flags.is_enabled("aasist_antispoof_enabled"),
    }
    return {"speechbrain": sb, "whisper": wh, "silero": silero, "aasist": aasist}


def _cohort_health() -> dict:
    p = resolve_path(get_config().get("matching", {}).get("asnorm_cohort_file", "data/cohort/cohort.npz"))
    out = {"path": os.path.relpath(p, BASE_DIR), "present": os.path.isfile(p), "size": 0, "dim": None, "arrays": []}
    if out["present"]:
        try:
            import numpy as np
            with np.load(p, allow_pickle=False) as z:
                out["arrays"] = list(z.files)
                arr = z[z.files[0]] if z.files else None
                if arr is not None and arr.ndim >= 1:
                    out["size"] = int(arr.shape[0])
                    out["dim"] = int(arr.shape[1]) if arr.ndim > 1 else None
        except Exception as e:
            out["error"] = type(e).__name__
    return out


def _db_health() -> dict:
    path = _sqlite_path(DATABASE_URL)
    if not path:
        return {"engine": DATABASE_URL.split(":", 1)[0], "path": None, "size_bytes": None}
    full = resolve_path(path)
    size = os.path.getsize(full) if os.path.exists(full) else 0
    wal = os.path.getsize(full + "-wal") if os.path.exists(full + "-wal") else 0
    return {
        "engine": "sqlite",
        "path": os.path.relpath(full, BASE_DIR),
        "size_bytes": size,
        "wal_bytes": wal,
        "encrypted_at_rest": bool(os.getenv("VM_SQLCIPHER_KEY")),
    }


@router.get("/health")
async def ops_health(db: AsyncSession = Depends(get_db), _: User = Depends(require_ops_viewer)):
    from app.api.health import START_TIME
    try:
        du = shutil.disk_usage(BASE_DIR)
        disk = {
            "total_bytes": du.total,
            "free_bytes": du.free,
            "used_bytes": du.used,
            "free_pct": round(du.free / du.total * 100.0, 1) if du.total else None,
        }
    except OSError:
        disk = {"total_bytes": None, "free_bytes": None, "used_bytes": None, "free_pct": None}
    job = await db.get(ScheduledJob, "audit_chain_verify")
    audit_rows = (await db.execute(select(func.count(AuditLog.id)))).scalar() or 0
    from scripts.backup import list_backups
    bks = list_backups()
    pkgs = [
        "fastapi", "uvicorn", "sqlalchemy", "pydantic", "torch", "torchaudio", "speechbrain",
        "faster-whisper", "silero-vad", "onnxruntime", "numpy", "openpyxl", "cryptography",
        "argon2-cffi", "python-jose",
    ]
    return {
        "status": "ok",
        "checked_at": utcnow().isoformat(),
        "uptime_seconds": round((datetime.now(timezone.utc) - START_TIME).total_seconds(), 1),
        "python": sys.version.split()[0],
        "platform": platform.platform(terse=True),
        "packages": {p: _pkg_version(p) for p in pkgs},
        "models": _models_health(),
        "database": _db_health(),
        "disk": disk,
        "cohort": _cohort_health(),
        "audit_chain": {
            "rows": int(audit_rows),
            "last_verified_at": _iso(job.last_run_at) if job else None,
            "last_status": job.last_status if job else None,
            "last_result": json.loads(job.last_result) if job and job.last_result else None,
        },
        "backups": {"count": len(bks), "latest": bks[0]["created_at"] if bks else None},
    }


# ── Feature Flags ────────────────────────────────────────────────────────────

@router.get("/flags")
async def get_flags(db: AsyncSession = Depends(get_db), _: User = Depends(require_ops_viewer)):
    cfg = get_config()
    live = [
        {
            "key": k,
            "section": s,
            "setting_key": sk,
            "label": lbl,
            "enabled": bool(cfg.get(s, {}).get(sk, False)),
            "managed_by": "PATCH /settings",
        }
        for (s, sk, k, lbl) in LIVE_SETTING_TOGGLES
    ]
    return {"items": await feature_flags.list_flags(db), "live_settings": live}


class FlagPatch(BaseModel):
    enabled: bool


@router.patch("/flags/{key}")
async def patch_flag(
    key: str,
    body: FlagPatch,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_stepup),
):
    deny_read_only(admin)
    if key not in feature_flags.REGISTRY:
        raise HTTPException(status_code=404, detail="Unknown feature flag")
    before = await feature_flags.is_enabled_async(db, key)
    await feature_flags.set_flag(db, key, body.enabled, actor_id=admin.id)
    await write_audit(
        db,
        "feature_flag_updated",
        actor_id=admin.id,
        request=request,
        details={"flag": key, "from": before, "to": bool(body.enabled)},
    )
    await db.commit()
    feature_flags.invalidate_cache()
    items = await feature_flags.list_flags(db)
    return next(i for i in items if i["key"] == key)


# ── Encrypted Local Backups ──────────────────────────────────────────────────

def _backup_path(name: str) -> str:
    from scripts.backup import resolve_backup
    try:
        return resolve_backup(name)
    except (ValueError, FileNotFoundError):
        raise HTTPException(status_code=404, detail="Backup not found")


@router.get("/backups")
async def list_backups(_: User = Depends(require_ops_viewer)):
    from scripts.backup import list_backups as _list

    return {
        "items": _list(),
        "directory": "data/backups",
        "encryption": "Fernet (AES-128-CBC + HMAC-SHA256) with VM_ENCRYPTION_KEY",
    }


@router.post("/backups", status_code=201)
async def create_backup(
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_stepup),
):
    deny_read_only(admin)
    _rate(request, "backup", admin.id, "6/hour")
    from scripts.backup import backup_sha256, create_backup as _create

    db_file = _sqlite_path(DATABASE_URL)
    try:
        path = _create(out_dir="data/backups", db_path=resolve_path(db_file) if db_file else None)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Backup failed: {exc}")
    name = os.path.basename(path)
    sha = backup_sha256(path)
    size = os.path.getsize(path)
    await write_audit(
        db,
        "backup_created",
        actor_id=admin.id,
        details={"backup": name, "sha256": sha, "size_bytes": size},
        request=request,
    )
    await db.commit()
    return {
        "name": name,
        "size_bytes": size,
        "sha256": sha,
        "created_at": datetime.fromtimestamp(os.stat(path).st_mtime, tz=timezone.utc).isoformat(),
    }


@router.post("/backups/{name}/verify")
async def verify_backup(
    name: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_stepup),
):
    deny_read_only(admin)
    _rate(request, "backup_verify", admin.id, "30/hour")
    from scripts.backup import verify_backup_detailed

    res = verify_backup_detailed(_backup_path(name))
    await write_audit(
        db,
        "backup_verified",
        actor_id=admin.id,
        details={"backup": name, "ok": res.get("ok"), "db_integrity": res.get("db_integrity")},
        request=request,
    )
    await db.commit()
    return res


@router.get("/backups/{name}/download")
async def download_backup(
    name: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_stepup),
):
    _rate(request, "backup_download", admin.id, "10/hour")
    path = _backup_path(name)
    await write_audit(
        db,
        "backup_downloaded",
        actor_id=admin.id,
        details={"backup": name},
        request=request,
    )
    await db.commit()
    resp = FileResponse(path, media_type="application/octet-stream", filename=name)
    resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.post("/backups/{name}/restore")
async def restore_backup(
    name: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_stepup),
):
    deny_read_only(admin)
    _rate(request, "backup", admin.id, "6/hour")
    from scripts.backup import restore_to_staging

    path = _backup_path(name)
    try:
        res = restore_to_staging(path)
    except ValueError as e:
        await write_audit(
            db,
            "backup_restore_failed",
            actor_id=admin.id,
            request=request,
            details={"backup": name, "reason": str(e)[:200]},
        )
        await db.commit()
        raise HTTPException(status_code=422, detail=f"Restore refused: {e}")
    await write_audit(
        db,
        "backup_restore_staged",
        actor_id=admin.id,
        request=request,
        details={"backup": name, "staging_dir": res["staging_dir"], "db_integrity": res["db_integrity"]},
    )
    await db.commit()
    return {**res, "live_database_modified": False}


@router.get("/restores")
async def list_restores(_: User = Depends(require_ops_viewer)):
    from scripts.backup import list_staged_restores
    return {"items": list_staged_restores()}


# ── Company Holiday Calendar ─────────────────────────────────────────────────

@router.get("/holidays")
async def list_holidays(
    year: Optional[int] = Query(None, ge=2000, le=2100),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    y = year or utcnow().year
    rows = (
        await db.execute(
            select(Holiday)
            .where(Holiday.date >= date(y, 1, 1), Holiday.date <= date(y, 12, 31))
            .order_by(Holiday.date)
        )
    ).scalars().all()
    return {"year": y, "items": [_holiday_dict(h) for h in rows]}


@router.post("/holidays", status_code=201)
async def create_holiday(
    body: HolidayIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_admin),
):
    deny_read_only(admin)
    d = _pdate(body.date)
    dept = (body.department or "").strip() or None
    dup = (
        await db.execute(
            select(Holiday.id).where(
                Holiday.date == d,
                Holiday.department.is_(None) if dept is None else Holiday.department == dept,
            )
        )
    ).scalar_one_or_none()
    if dup:
        raise HTTPException(status_code=409, detail="A holiday already exists on that date.")
    h = Holiday(date=d, name=body.name.strip(), department=dept, optional=body.optional, created_by=admin.id)
    db.add(h)
    await db.flush()
    await write_audit(
        db,
        "holiday_created",
        actor_id=admin.id,
        target_id=h.id,
        details={"date": d.isoformat(), "name": h.name, "department": dept, "optional": h.optional},
        request=request,
    )
    await db.commit()
    return _holiday_dict(h)


@router.patch("/holidays/{holiday_id}")
async def update_holiday(
    holiday_id: str,
    body: HolidayPatch,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_admin),
):
    deny_read_only(admin)
    h = await db.get(Holiday, holiday_id)
    if h is None:
        raise HTTPException(status_code=404, detail="Holiday not found")
    if body.date is not None:
        h.date = _pdate(body.date)
    if body.name is not None:
        h.name = body.name.strip()
    if body.department is not None:
        h.department = body.department.strip() or None
    if body.optional is not None:
        h.optional = body.optional
    await write_audit(
        db,
        "holiday_updated",
        actor_id=admin.id,
        target_id=h.id,
        details=body.model_dump(exclude_none=True),
        request=request,
    )
    await db.commit()
    return _holiday_dict(h)


@router.delete("/holidays/{holiday_id}")
async def delete_holiday(
    holiday_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_admin),
):
    deny_read_only(admin)
    h = await db.get(Holiday, holiday_id)
    if h is None:
        raise HTTPException(status_code=404, detail="Holiday not found")
    await write_audit(
        db,
        "holiday_deleted",
        actor_id=admin.id,
        target_id=h.id,
        details={"date": h.date.isoformat(), "name": h.name},
        request=request,
    )
    await db.delete(h)
    await db.commit()
    return {"detail": "Holiday deleted"}


# ── Leave Balances (Admin Adjustments) ───────────────────────────────────────

class BalanceIn(BaseModel):
    year: int = Field(ge=2000, le=2100)
    leave_type: str
    allotted: float = Field(ge=0, le=365)
    carried: float = Field(0.0, ge=0, le=365)


@router.get("/leave-balances/{user_id}")
async def get_balances(
    user_id: str,
    year: Optional[int] = Query(None, ge=2000, le=2100),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_ops_viewer),
):
    if await db.get(User, user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    y = year or utcnow().year
    return {"user_id": user_id, "year": y, "items": await balances(db, user_id, y)}


@router.put("/leave-balances/{user_id}")
async def put_balance(
    user_id: str,
    body: BalanceIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_admin),
):
    deny_read_only(admin)
    if await db.get(User, user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    if body.leave_type not in LEAVE_TYPES or body.leave_type == "unpaid":
        raise HTTPException(status_code=422, detail="leave_type must be annual, sick, casual or comp_off")
    row = (
        await db.execute(
            select(LeaveBalance).where(
                LeaveBalance.user_id == user_id,
                LeaveBalance.year == body.year,
                LeaveBalance.leave_type == body.leave_type,
            )
        )
    ).scalars().first()
    if row is None:
        row = LeaveBalance(user_id=user_id, year=body.year, leave_type=body.leave_type)
        db.add(row)
    row.allotted, row.carried, row.updated_by = body.allotted, body.carried, admin.id
    await write_audit(
        db,
        "leave_balance_updated",
        actor_id=admin.id,
        target_id=user_id,
        request=request,
        details=body.model_dump(),
    )
    await db.commit()
    return {"user_id": user_id, "year": body.year, "items": await balances(db, user_id, body.year)}


# ── Security Session & Lockout Controls ──────────────────────────────────────

@router.get("/sessions")
async def list_active_sessions(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_ops_viewer),
):
    now = utcnow()
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    tokens = (
        await db.execute(
            select(RefreshToken)
            .where(RefreshToken.revoked == False)
            .order_by(RefreshToken.created_at.desc())
            .limit(100)
        )
    ).scalars().all()
    items = []
    for rt in tokens:
        if rt.expires_at and ensure_utc(rt.expires_at) < now:
            continue
        u = users.get(rt.user_id)
        items.append({
            "id": rt.id,
            "session_id": rt.session_id,
            "user_id": rt.user_id,
            "username": u.username if u else "unknown",
            "full_name": u.full_name if u else "Unknown",
            "role": u.role.value if u else "",
            "device_id": rt.device_id or "Web Browser",
            "ip_address": rt.ip_address,
            "created_at": _iso(rt.created_at),
            "expires_at": _iso(rt.expires_at),
        })
    locked_users = [
        {
            "id": u.id,
            "username": u.username,
            "full_name": u.full_name,
            "role": u.role.value,
            "failed_login_count": u.failed_login_count,
            "locked_until": _iso(u.locked_until),
        }
        for u in users.values()
        if u.locked_until and ensure_utc(u.locked_until) > now
    ]
    return {"sessions": items, "locked_users": locked_users}


@router.post("/users/{user_id}/unlock")
async def unlock_user_account(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    deny_read_only(admin)
    u = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "User not found")
    u.failed_login_count = 0
    u.locked_until = None
    u.lockout_count = 0
    await write_audit(
        db,
        "user_unlocked",
        actor_id=admin.id,
        target_id=u.id,
        request=request,
    )
    await db.commit()
    return {"detail": f"Unlocked @{u.username}"}


@router.post("/users/{user_id}/force-logout")
async def force_logout_user(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    deny_read_only(admin)
    u = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "User not found")
    u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
    rows = (
        await db.execute(select(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked == False))
    ).scalars().all()
    for rt in rows:
        rt.revoked = True
        rt.revoked_at = utcnow()
        rt.revoke_reason = "admin_force_logout"
    await write_audit(
        db,
        "user_force_logged_out",
        actor_id=admin.id,
        target_id=u.id,
        details={"revoked_sessions": len(rows)},
        request=request,
    )
    await db.commit()
    return {"detail": f"Revoked {len(rows)} active session(s) for @{u.username}"}


# ── Audit Export (CSV / JSON) ────────────────────────────────────────────────

@router.get("/audit-export")
async def export_audit_log(
    format: str = Query("csv", pattern="^(csv|json)$"),
    limit: int = Query(500, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_ops_viewer),
):
    rows = (
        await db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))
    ).scalars().all()
    if format == "json":
        payload = [
            {
                "id": r.id,
                "timestamp": _iso(r.timestamp),
                "action": r.action,
                "actor_id": r.actor_id,
                "target_id": r.target_id,
                "ip_address": r.ip_address,
                "details": json.loads(r.details) if r.details else {},
                "row_hash": r.row_hash,
            }
            for r in rows
        ]
        buf = io.BytesIO(json.dumps(payload, indent=2).encode("utf-8"))
        return StreamingResponse(
            buf,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="taskmeet_audit_log.json"'},
        )

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["ID", "Timestamp (UTC)", "Event", "Actor ID", "Target ID", "IP Address", "Details", "Row Hash"])
    for r in rows:
        writer.writerow([r.id, _iso(r.timestamp) or "", r.action, r.actor_id or "", r.target_id or "", r.ip_address or "", r.details or "", r.row_hash])
    return StreamingResponse(
        io.BytesIO(out.getvalue().encode("utf-8")),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="taskmeet_audit_log.csv"'},
    )


# ── DPDP Data-Subject Export (Admin) ─────────────────────────────────────────

@router.get("/dsr/{user_id}/export")
async def dsr_export(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_ops_stepup),
):
    ratelimit.enforce(request, "export", subject=admin.id)
    u = await db.get(User, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="User not found")
    consents = (await db.execute(select(Consent).where(Consent.user_id == u.id))).scalars().all()
    tasks = (await db.execute(select(Task).where(Task.assignee_id == u.id))).scalars().all()
    entries = (await db.execute(select(TimeEntry).where(TimeEntry.user_id == u.id))).scalars().all()
    leaves = (await db.execute(select(LeaveRequest).where(LeaveRequest.user_id == u.id))).scalars().all()
    goals = (await db.execute(select(Goal).where(Goal.owner_id == u.id))).scalars().all()
    krs = (
        await db.execute(select(KeyResult).where(KeyResult.goal_id.in_([g.id for g in goals] or [""])))
    ).scalars().all()
    notif_count = (await db.execute(select(func.count(Notification.id)).where(Notification.user_id == u.id))).scalar() or 0
    emb_count = (await db.execute(select(func.count(Embedding.id)).where(Embedding.user_id == u.id))).scalar() or 0
    att_count = (await db.execute(select(func.count(Attendance.id)).where(Attendance.user_id == u.id))).scalar() or 0
    payload = {
        "generated_at": utcnow().isoformat(),
        "generated_by": admin.id,
        "legal_basis": "DPDP Act 2023 — right to access",
        "user": {
            "id": u.id,
            "username": u.username,
            "email": u.email,
            "full_name": u.full_name,
            "role": u.role.value,
            "department": u.department,
            "is_active": u.is_active,
            "created_at": _iso(u.created_at),
            "voice_registered": u.voice_registered,
            "on_leave": u.on_leave,
            "current_mood": u.current_mood,
            "streak_count": u.streak_count,
            "totp_enabled": bool(u.totp_enabled),
            "has_pin": bool(u.pin_hash),
        },
        "consents": [
            {"version": c.version, "given_at": _iso(c.given_at), "withdrawn_at": _iso(c.withdrawn_at), "purpose": c.purpose}
            for c in consents
        ],
        "voice_embeddings_count": int(emb_count),
        "attendance_records_count": int(att_count),
        "notifications_count": int(notif_count),
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "status": t.status,
                "priority": t.priority,
                "deadline": _iso(t.deadline),
                "logged_minutes": t.logged_minutes,
            }
            for t in tasks
        ],
        "time_entries": [
            {"id": e.id, "task_id": e.task_id, "started_at": _iso(e.started_at), "ended_at": _iso(e.ended_at), "minutes": e.minutes, "note": e.note}
            for e in entries
        ],
        "leave_requests": [
            {
                "id": r.id,
                "leave_type": r.leave_type,
                "start_date": r.start_date.isoformat(),
                "end_date": r.end_date.isoformat(),
                "days": r.days,
                "status": r.status,
                "reason": r.reason,
            }
            for r in leaves
        ],
        "goals": [
            {
                "id": g.id,
                "title": g.title,
                "quarter": g.quarter,
                "status": g.status,
                "key_results": [
                    {"title": k.title, "current": k.current_value, "target": k.target_value}
                    for k in krs if k.goal_id == g.id
                ],
            }
            for g in goals
        ],
        "note": "Raw voice audio is never stored; only encrypted embeddings (counted above) are kept.",
    }
    await write_audit(
        db,
        "dsr_exported",
        actor_id=admin.id,
        target_id=u.id,
        request=request,
        details={"sections": ["profile", "consents", "tasks", "time", "leave", "goals"]},
    )
    await db.commit()
    stamp = utcnow().strftime("%Y%m%d_%H%M%S")
    return JSONResponse(
        payload,
        headers={
            "Content-Disposition": f'attachment; filename="dsr_{u.id[:8]}_{stamp}.json"',
            "Cache-Control": "no-store",
        },
    )


# ── Local ASR Status ─────────────────────────────────────────────────────────

@router.get("/asr")
async def get_asr_status(_: User = Depends(require_ops_viewer)):
    return whisper_service.asr_status()
