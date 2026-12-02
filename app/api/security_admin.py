"""
app/api/security_admin.py — Security Center API (Admin; Auditor read-only).

  GET    /admin/security/overview
  GET    /admin/security/sessions                      ?user_id=
  DELETE /admin/security/sessions/{session_id}         (admin, step-up)
  POST   /admin/security/users/{user_id}/force-logout  (admin, step-up)
  POST   /admin/security/users/{user_id}/unlock        (admin, step-up)
  POST   /admin/security/users/{user_id}/require-password-change (admin, step-up)
  POST   /admin/security/users/{user_id}/reset-mfa     (admin, step-up)
  GET    /admin/security/login-history                 ?user_id=&success=&since=&limit=&offset=
  GET    /admin/security/lockouts
  GET    /admin/security/mfa
  GET    /admin/security/policy
  PATCH  /admin/security/policy                        (admin, step-up)
  GET    /admin/security/audit                         ?action=&actor_id=&target_id=&since=&until=&q=&limit=&offset=
  GET    /admin/security/audit/export                  ?format=json|csv (step-up; signed)
  POST   /admin/security/audit/verify                  (run chain verification now)
  GET    /admin/security/jobs
  GET/POST /admin/security/incidents, PATCH /admin/security/incidents/{id}
  GET/POST /admin/security/consent-policies, POST /admin/security/consent-policies/{version}/activate
  GET    /admin/security/rbac-matrix                   (read-only, introspected from routes)
"""
from __future__ import annotations

import copy
import csv
import io
import json
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config, save_config
from app.core.security import ratelimit
from app.core.security.audit import sign_export, verify_audit_chain, write_audit
from app.core.security.auth import (
    ensure_utc, mfa_required_for, require_governance_viewer, require_roles, require_step_up, utcnow,
)
from app.core.security.scope import deny_read_only
from app.db.models import AuditLog, RefreshToken, RoleEnum, User
from app.db.models_security import BreachIncident, ConsentPolicy, LoginEvent, ScheduledJob
from app.db.session import get_db

router = APIRouter(prefix="/admin/security", tags=["security-center"])
require_sec_viewer = require_roles(RoleEnum.admin, RoleEnum.auditor)
require_sec_admin_stepup = require_step_up(RoleEnum.admin)


def _iso(dt) -> Optional[str]:
    return ensure_utc(dt).isoformat() if dt else None


def _parse_dt(v: Optional[str]) -> Optional[datetime]:
    if not v:
        return None
    try:
        return ensure_utc(datetime.fromisoformat(v.replace("Z", "+00:00")))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid ISO date: {v}")


async def _get_user(db: AsyncSession, user_id: str) -> User:
    u = await db.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    return u


# ── Overview ──────────────────────────────────────────────────────────────────

@router.get("/overview")
async def overview(db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    now = utcnow()
    since = now.replace(microsecond=0) - __import__("datetime").timedelta(hours=24)
    active_sessions = (await db.execute(select(func.count(func.distinct(RefreshToken.session_id))).where(
        RefreshToken.revoked == False, RefreshToken.expires_at > now))).scalar() or 0  # noqa: E712
    users = (await db.execute(select(User).where(User.is_active == True))).scalars().all()  # noqa: E712
    locked = [u for u in users if u.locked_until and ensure_utc(u.locked_until) > now]
    mfa_missing = [u for u in users if mfa_required_for(u) and not u.totp_enabled]
    failed_24h = (await db.execute(select(func.count(LoginEvent.id)).where(
        LoginEvent.success == False, LoginEvent.created_at >= since))).scalar() or 0  # noqa: E712
    ok_24h = (await db.execute(select(func.count(LoginEvent.id)).where(
        LoginEvent.success == True, LoginEvent.created_at >= since))).scalar() or 0  # noqa: E712
    job = await db.get(ScheduledJob, "audit_chain_verify")
    open_incidents = (await db.execute(select(func.count(BreachIncident.id)).where(
        BreachIncident.status != "closed"))).scalar() or 0
    return {
        "active_sessions": int(active_sessions),
        "locked_accounts": len(locked),
        "mfa_required_missing": len(mfa_missing),
        "must_change_password": sum(1 for u in users if u.must_change_password),
        "failed_logins_24h": int(failed_24h),
        "successful_logins_24h": int(ok_24h),
        "open_incidents": int(open_incidents),
        "audit_chain_last_verified": {"at": _iso(job.last_run_at) if job else None,
                                      "status": job.last_status if job else None},
        "lan_mode": bool(get_config().get("network", {}).get("lan_mode", False)),
    }


# ── Sessions ──────────────────────────────────────────────────────────────────

@router.get("/sessions")
async def list_sessions(user_id: Optional[str] = None, limit: int = Query(200, ge=1, le=1000),
                        db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    now = utcnow()
    stmt = select(RefreshToken, User).join(User, User.id == RefreshToken.user_id).where(
        RefreshToken.revoked == False, RefreshToken.expires_at > now)  # noqa: E712
    if user_id:
        stmt = stmt.where(RefreshToken.user_id == user_id)
    rows = (await db.execute(stmt.order_by(RefreshToken.created_at.desc()).limit(limit))).all()
    seen, items = set(), []
    for rt, u in rows:
        key = rt.session_id or rt.id
        if key in seen:
            continue
        seen.add(key)
        items.append({"session_id": key, "user_id": u.id, "username": u.username, "role": u.role.value,
                      "ip_address": rt.ip_address, "user_agent": rt.user_agent, "created_at": _iso(rt.created_at),
                      "last_used_at": _iso(rt.last_used_at), "expires_at": _iso(rt.expires_at),
                      "absolute_expires_at": _iso(rt.absolute_expires_at), "mfa_verified": bool(rt.mfa_verified),
                      "client": "web" if rt.via_cookie else "api"})
    return {"items": items, "total": len(items)}


@router.delete("/sessions/{session_id}")
async def admin_revoke_session(session_id: str, request: Request, db: AsyncSession = Depends(get_db),
                               admin: User = Depends(require_sec_admin_stepup)):
    rows = (await db.execute(select(RefreshToken).where(
        or_(RefreshToken.session_id == session_id, RefreshToken.id == session_id)))).scalars().all()
    if not rows:
        raise HTTPException(status_code=404, detail="Session not found")
    for r in rows:
        if not r.revoked:
            r.revoked, r.revoked_at, r.revoke_reason = True, utcnow(), "admin_revoke"
    await write_audit(db, "admin_session_revoked", actor_id=admin.id, target_id=rows[0].user_id, request=request)
    await db.commit()
    return {"detail": "Session revoked"}


@router.post("/users/{user_id}/force-logout")
async def force_logout(user_id: str, request: Request, db: AsyncSession = Depends(get_db),
                       admin: User = Depends(require_sec_admin_stepup)):
    u = await _get_user(db, user_id)
    u.token_version = int(u.token_version or 1) + 1
    for r in (await db.execute(select(RefreshToken).where(RefreshToken.user_id == u.id,
                                                          RefreshToken.revoked == False))).scalars().all():  # noqa: E712
        r.revoked, r.revoked_at, r.revoke_reason = True, utcnow(), "forced_logout"
    await write_audit(db, "admin_forced_logout", actor_id=admin.id, target_id=u.id, request=request)
    await db.commit()
    return {"detail": "All sessions for this user were ended."}


@router.post("/users/{user_id}/unlock")
async def unlock_user(user_id: str, request: Request, db: AsyncSession = Depends(get_db),
                      admin: User = Depends(require_sec_admin_stepup)):
    u = await _get_user(db, user_id)
    u.locked_until, u.failed_login_count, u.lockout_count = None, 0, 0
    await write_audit(db, "admin_account_unlocked", actor_id=admin.id, target_id=u.id, request=request)
    await db.commit()
    return {"detail": "Account unlocked."}


@router.post("/users/{user_id}/require-password-change")
async def require_password_change(user_id: str, request: Request, db: AsyncSession = Depends(get_db),
                                  admin: User = Depends(require_sec_admin_stepup)):
    u = await _get_user(db, user_id)
    u.must_change_password = True
    await write_audit(db, "admin_required_password_change", actor_id=admin.id, target_id=u.id, request=request)
    await db.commit()
    return {"detail": "User must change password at next sign-in."}


@router.post("/users/{user_id}/reset-mfa")
async def reset_mfa(user_id: str, request: Request, db: AsyncSession = Depends(get_db),
                    admin: User = Depends(require_sec_admin_stepup)):
    from app.core.security.auth import ensure_mfa_grace
    u = await _get_user(db, user_id)
    u.totp_enabled, u.totp_secret, u.mfa_grace_until = False, None, None
    if u.non_voice_method == "totp":
        u.non_voice_method = None
    ensure_mfa_grace(u)
    u.token_version = int(u.token_version or 1) + 1
    await write_audit(db, "admin_mfa_reset", actor_id=admin.id, target_id=u.id, request=request)
    await db.commit()
    return {"detail": "Two-factor reset; the user must enrol again (grace window applies)."}


# ── Login history, lockouts, MFA status ─────────────────────────────────────

@router.get("/login-history")
async def login_history(user_id: Optional[str] = None, success: Optional[bool] = None, since: Optional[str] = None,
                        limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
                        db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    conds = []
    if user_id:
        conds.append(LoginEvent.user_id == user_id)
    if success is not None:
        conds.append(LoginEvent.success == success)
    if since:
        conds.append(LoginEvent.created_at >= _parse_dt(since))
    base = select(LoginEvent).where(and_(*conds)) if conds else select(LoginEvent)
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar() or 0
    rows = (await db.execute(base.order_by(LoginEvent.created_at.desc()).offset(offset).limit(limit))).scalars().all()
    names = {u.id: u.username for u in (await db.execute(select(User))).scalars().all()}
    return {"total": int(total), "items": [
        {"id": r.id, "user_id": r.user_id, "username": names.get(r.user_id), "success": r.success, "reason": r.reason,
         "ip_address": r.ip_address, "user_agent": r.user_agent, "at": _iso(r.created_at)} for r in rows]}


@router.get("/lockouts")
async def lockouts(db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    now = utcnow()
    users = (await db.execute(select(User))).scalars().all()
    return {"items": [
        {"user_id": u.id, "username": u.username, "role": u.role.value, "locked_until": _iso(u.locked_until),
         "locked": bool(u.locked_until and ensure_utc(u.locked_until) > now),
         "failed_login_count": int(u.failed_login_count or 0), "lockout_count": int(u.lockout_count or 0),
         "last_failed_login_at": _iso(u.last_failed_login_at)}
        for u in users if (u.locked_until and ensure_utc(u.locked_until) > now) or (u.failed_login_count or 0) > 0]}


@router.get("/mfa")
async def mfa_status(db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    from app.core.security.auth import mfa_setup_overdue
    users = (await db.execute(select(User).where(User.is_active == True))).scalars().all()  # noqa: E712
    return {"items": [
        {"user_id": u.id, "username": u.username, "role": u.role.value, "totp_enabled": bool(u.totp_enabled),
         "has_pin": bool(u.pin_hash), "mfa_required": mfa_required_for(u), "grace_until": _iso(u.mfa_grace_until),
         "overdue": mfa_setup_overdue(u), "must_change_password": bool(u.must_change_password)} for u in users]}


# ── Policy ────────────────────────────────────────────────────────────────────

POLICY_KEYS = {
    "password_min_length": int, "password_max_length": int, "password_require_upper": bool,
    "password_require_digit": bool, "password_require_special": bool, "password_block_breached": bool,
    "max_login_failures": int, "lockout_minutes": int, "lockout_max_minutes": int,
    "mfa_required_roles": list, "mfa_grace_hours": int, "idle_lock_minutes": int,
    "absolute_session_hours": int, "step_up_window_minutes": int, "access_token_expire_minutes": int,
    "refresh_token_expire_days": int,
}
POLICY_BOUNDS = {"password_min_length": (8, 64), "password_max_length": (32, 256), "max_login_failures": (3, 20),
                 "lockout_minutes": (1, 1440), "lockout_max_minutes": (5, 10080), "mfa_grace_hours": (0, 720),
                 "idle_lock_minutes": (1, 120), "absolute_session_hours": (1, 168), "step_up_window_minutes": (1, 60),
                 "access_token_expire_minutes": (5, 60), "refresh_token_expire_days": (1, 30)}


@router.get("/policy")
async def get_policy(_: User = Depends(require_sec_viewer)):
    a = get_config().get("auth", {})
    return {k: a.get(k) for k in POLICY_KEYS}


class PolicyPatch(BaseModel):
    values: dict = Field(default_factory=dict)


@router.patch("/policy")
async def patch_policy(body: PolicyPatch, request: Request, db: AsyncSession = Depends(get_db),
                       admin: User = Depends(require_sec_admin_stepup)):
    cfg = copy.deepcopy(get_config())
    auth_cfg = cfg.setdefault("auth", {})
    changed = {}
    for k, v in body.values.items():
        if k not in POLICY_KEYS:
            raise HTTPException(status_code=422, detail=f"Unknown policy key: {k}")
        typ = POLICY_KEYS[k]
        if typ is list:
            if not isinstance(v, list) or any(r not in {x.value for x in RoleEnum} for r in v):
                raise HTTPException(status_code=422, detail="mfa_required_roles must be a list of roles")
        elif typ is bool:
            v = bool(v)
        else:
            v = int(v)
            lo, hi = POLICY_BOUNDS.get(k, (0, 10 ** 6))
            if not lo <= v <= hi:
                raise HTTPException(status_code=422, detail=f"{k} must be between {lo} and {hi}")
        auth_cfg[k] = v
        changed[k] = v
    if changed:
        save_config(cfg)
        await write_audit(db, "security_policy_updated", actor_id=admin.id, request=request, details=changed)
        await db.commit()
    return {k: auth_cfg.get(k) for k in POLICY_KEYS}


# ── Audit log: filter, export (signed), verify ────────────────────────────────

def _audit_query(action, actor_id, target_id, since, until, q):
    conds = []
    if action:
        conds.append(AuditLog.action.like(f"{action}%"))
    if actor_id:
        conds.append(AuditLog.actor_id == actor_id)
    if target_id:
        conds.append(AuditLog.target_id == target_id)
    if since:
        conds.append(AuditLog.timestamp >= _parse_dt(since))
    if until:
        conds.append(AuditLog.timestamp <= _parse_dt(until))
    if q:
        like = f"%{q[:100]}%"
        conds.append(or_(AuditLog.action.like(like), AuditLog.details.like(like), AuditLog.ip_address.like(like)))
    return select(AuditLog).where(and_(*conds)) if conds else select(AuditLog)


def _audit_row(r: AuditLog) -> dict:
    return {"id": r.id, "action": r.action, "actor_id": r.actor_id, "target_id": r.target_id, "details": r.details,
            "ip_address": r.ip_address, "user_agent": r.user_agent, "timestamp": _iso(r.timestamp),
            "hash_alg": r.hash_alg or "sha256", "row_hash": r.row_hash}


@router.get("/audit")
async def audit_search(action: Optional[str] = None, actor_id: Optional[str] = None, target_id: Optional[str] = None,
                       since: Optional[str] = None, until: Optional[str] = None, q: Optional[str] = None,
                       limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                       db: AsyncSession = Depends(get_db), _: User = Depends(require_governance_viewer)):
    base = _audit_query(action, actor_id, target_id, since, until, q)
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar() or 0
    rows = (await db.execute(base.order_by(AuditLog.id.desc()).offset(offset).limit(limit))).scalars().all()
    actions = [a for (a,) in (await db.execute(select(AuditLog.action).distinct().order_by(AuditLog.action))).all()]
    return {"total": int(total), "items": [_audit_row(r) for r in rows], "actions": actions}


@router.get("/audit/export")
async def audit_export(request: Request, format: str = Query("json", pattern="^(json|csv)$"),
                       action: Optional[str] = None, actor_id: Optional[str] = None, target_id: Optional[str] = None,
                       since: Optional[str] = None, until: Optional[str] = None, q: Optional[str] = None,
                       db: AsyncSession = Depends(get_db),
                       user: User = Depends(require_step_up(RoleEnum.admin, RoleEnum.auditor, RoleEnum.manager))):
    ratelimit.enforce(request, "export", subject=user.id)
    rows = (await db.execute(_audit_query(action, actor_id, target_id, since, until, q)
                             .order_by(AuditLog.id.asc()).limit(50000))).scalars().all()
    verification = await verify_audit_chain(db)
    payload = {"exported_at": utcnow().isoformat(), "exported_by": user.id, "filters":
               {"action": action, "actor_id": actor_id, "target_id": target_id, "since": since, "until": until, "q": q},
               "chain_verification": verification, "rows": [_audit_row(r) for r in rows]}
    signed = sign_export(payload)
    await write_audit(db, "audit_exported", actor_id=user.id, request=request,
                      details={"format": format, "rows": len(rows)})
    await db.commit()
    stamp = utcnow().strftime("%Y%m%d_%H%M%S")
    if format == "json":
        return JSONResponse(signed, headers={"Content-Disposition": f'attachment; filename="taskmeet_audit_{stamp}.json"'})
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = ["id", "timestamp", "action", "actor_id", "target_id", "ip_address", "user_agent", "details", "hash_alg", "row_hash"]
    w.writerow(cols)
    for r in payload["rows"]:
        w.writerow([("'" + str(r[c])) if str(r[c] or "")[:1] in ("=", "+", "-", "@") else r[c] for c in cols])  # CSV-injection safe
    w.writerow([])
    w.writerow(["# signature", signed["signature"]["alg"], signed["signature"]["value"], signed["signature"]["key_id"]])
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="taskmeet_audit_{stamp}.csv"'})


@router.post("/audit/verify")
async def audit_verify_now(request: Request, db: AsyncSession = Depends(get_db),
                           user: User = Depends(require_governance_viewer)):
    from app.services.scheduled_jobs import run_audit_chain_verification
    res = await run_audit_chain_verification(db)
    await db.commit()
    return res


@router.get("/jobs")
async def jobs(db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    rows = (await db.execute(select(ScheduledJob))).scalars().all()
    return {"items": [{"name": j.name, "last_run_at": _iso(j.last_run_at), "last_status": j.last_status,
                       "last_result": json.loads(j.last_result) if j.last_result else None} for j in rows]}


# ── DPDP breach-incident register ─────────────────────────────────────────────

class IncidentIn(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=3, max_length=5000)
    severity: str = Field("medium", pattern="^(low|medium|high|critical)$")
    affected_users: Optional[int] = Field(None, ge=0)
    data_categories: list[str] = Field(default_factory=list)
    detected_at: Optional[str] = None


class IncidentPatch(BaseModel):
    status: Optional[str] = Field(None, pattern="^(open|contained|notified|closed)$")
    severity: Optional[str] = Field(None, pattern="^(low|medium|high|critical)$")
    remediation: Optional[str] = Field(None, max_length=5000)
    board_notified: Optional[bool] = None
    users_notified: Optional[bool] = None
    affected_users: Optional[int] = Field(None, ge=0)


def _incident(i: BreachIncident) -> dict:
    return {"id": i.id, "title": i.title, "description": i.description, "severity": i.severity, "status": i.status,
            "detected_at": _iso(i.detected_at), "affected_users": i.affected_users,
            "data_categories": json.loads(i.data_categories or "[]"), "board_notified_at": _iso(i.board_notified_at),
            "users_notified_at": _iso(i.users_notified_at), "remediation": i.remediation, "reported_by": i.reported_by,
            "created_at": _iso(i.created_at), "updated_at": _iso(i.updated_at)}


@router.get("/incidents")
async def list_incidents(db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    rows = (await db.execute(select(BreachIncident).order_by(BreachIncident.detected_at.desc()))).scalars().all()
    return {"items": [_incident(i) for i in rows]}


@router.post("/incidents", status_code=201)
async def create_incident(body: IncidentIn, request: Request, db: AsyncSession = Depends(get_db),
                          admin: User = Depends(require_roles(RoleEnum.admin))):
    inc = BreachIncident(title=body.title, description=body.description, severity=body.severity,
                         affected_users=body.affected_users, data_categories=json.dumps(body.data_categories[:20]),
                         detected_at=_parse_dt(body.detected_at) or utcnow(), reported_by=admin.id)
    db.add(inc)
    await db.flush()
    await write_audit(db, "breach_incident_created", actor_id=admin.id, target_id=inc.id, request=request,
                      details={"severity": body.severity})
    await db.commit()
    return _incident(inc)


@router.patch("/incidents/{incident_id}")
async def update_incident(incident_id: str, body: IncidentPatch, request: Request, db: AsyncSession = Depends(get_db),
                          admin: User = Depends(require_roles(RoleEnum.admin))):
    inc = await db.get(BreachIncident, incident_id)
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")
    for f in ("status", "severity", "remediation", "affected_users"):
        v = getattr(body, f)
        if v is not None:
            setattr(inc, f, v)
    if body.board_notified:
        inc.board_notified_at = inc.board_notified_at or utcnow()
    if body.users_notified:
        inc.users_notified_at = inc.users_notified_at or utcnow()
    await write_audit(db, "breach_incident_updated", actor_id=admin.id, target_id=inc.id, request=request,
                      details=body.model_dump(exclude_none=True, exclude={"remediation"}))
    await db.commit()
    return _incident(inc)


# ── Consent versioning ────────────────────────────────────────────────────────

class ConsentPolicyIn(BaseModel):
    version: str = Field(pattern=r"^\d+\.\d+$")
    title: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=20, max_length=20000)


def _policy(p: ConsentPolicy) -> dict:
    return {"version": p.version, "title": p.title, "body": p.body, "is_active": p.is_active,
            "effective_at": _iso(p.effective_at), "created_at": _iso(p.created_at)}


@router.get("/consent-policies")
async def list_consent_policies(db: AsyncSession = Depends(get_db), _: User = Depends(require_sec_viewer)):
    rows = (await db.execute(select(ConsentPolicy).order_by(ConsentPolicy.created_at.desc()))).scalars().all()
    return {"items": [_policy(p) for p in rows],
            "config_version": get_config().get("enrollment", {}).get("consent_version", "1.0")}


@router.post("/consent-policies", status_code=201)
async def create_consent_policy(body: ConsentPolicyIn, request: Request, db: AsyncSession = Depends(get_db),
                                admin: User = Depends(require_roles(RoleEnum.admin))):
    if await db.get(ConsentPolicy, body.version):
        raise HTTPException(status_code=409, detail="That consent version already exists")
    p = ConsentPolicy(version=body.version, title=body.title, body=body.body, created_by=admin.id, is_active=False)
    db.add(p)
    await write_audit(db, "consent_policy_created", actor_id=admin.id, request=request, details={"version": body.version})
    await db.commit()
    return _policy(p)


@router.post("/consent-policies/{version}/activate")
async def activate_consent_policy(version: str, request: Request, db: AsyncSession = Depends(get_db),
                                  admin: User = Depends(require_step_up(RoleEnum.admin))):
    p = await db.get(ConsentPolicy, version)
    if not p:
        raise HTTPException(status_code=404, detail="Consent version not found")
    for other in (await db.execute(select(ConsentPolicy))).scalars().all():
        other.is_active = other.version == version
    p.effective_at = utcnow()
    cfg = copy.deepcopy(get_config())
    cfg.setdefault("enrollment", {})["consent_version"] = version
    save_config(cfg)
    await write_audit(db, "consent_policy_activated", actor_id=admin.id, request=request, details={"version": version})
    await db.commit()
    return _policy(p)


# ── Read-only RBAC matrix (introspected from the live route table) ────────────

ROLES = [r.value for r in RoleEnum]


def _route_roles(route) -> tuple[list[str], bool, bool]:
    """Return (roles allowed, requires step-up, public) by walking the dependency tree."""
    roles: Optional[set] = None
    step_up = False
    authed = False

    def walk(dep):
        nonlocal roles, step_up, authed
        for d in dep.dependencies:
            call = d.call
            name = getattr(call, "__qualname__", "")
            r = getattr(call, "__tm_roles__", None)
            if r is not None and "*" not in r:
                roles = set(r) if roles is None else roles & set(r)
            if getattr(call, "__tm_step_up__", False):
                step_up = True
            if name in ("get_current_user", "require_enrolled") or r is not None:
                authed = True
            walk(d)
    walk(route.dependant)
    allowed = sorted(roles) if roles is not None else (ROLES if authed else [])
    return allowed, step_up, not authed


@router.get("/rbac-matrix")
async def rbac_matrix(request: Request, _: User = Depends(require_governance_viewer)):
    from app.core.security.routes import iter_http_routes
    items = []
    for route in iter_http_routes(request.app.routes):
        if not getattr(route, "include_in_schema", True):
            continue
        allowed, step_up, public = _route_roles(route)
        for m in sorted(route.methods - {"HEAD", "OPTIONS"}):
            items.append({"method": m, "path": route.path, "tag": (getattr(route, "tags", None) or ["misc"])[0],
                          "roles": {r: (public or r in allowed) for r in ROLES}, "step_up": step_up,
                          "public": public, "read_only_for_auditor": m == "GET"})
    items.sort(key=lambda x: (x["tag"], x["path"], x["method"]))
    return {"roles": ROLES, "items": items, "note": "Generated from live route dependencies; object-level scope "
            "(department, ownership) is enforced additionally by app/core/security/scope.py."}
