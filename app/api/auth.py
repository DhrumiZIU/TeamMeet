"""
app/api/auth.py
Endpoints: POST /auth/login, /auth/refresh, /auth/logout, GET/PATCH /auth/me,
           GET /auth/policy, GET/DELETE /auth/sessions, POST /auth/sessions/revoke-others,
           POST /auth/step-up, /auth/change-password, /auth/totp/*, /auth/pin/setup, /auth/register.
Supports both Copy_app Bearer JSON clients and Main v2 cookie+CSRF session management.
"""
import asyncio
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security import ratelimit
from app.core.security.audit import client_meta, write_audit
from app.core.security.auth import (
    burn_dummy_verify,
    create_access_token,
    create_refresh_token_str,
    ensure_mfa_grace,
    ensure_unique_user_identity,
    ensure_utc,
    failed_attempt_delay,
    generate_totp_secret,
    get_absolute_session_hours,
    get_current_user,
    get_refresh_expire_days,
    get_totp_uri,
    hash_password,
    hash_token,
    is_locked,
    mfa_required_for,
    mfa_setup_overdue,
    record_failed_login,
    reset_failed_login,
    step_up_window_minutes,
    tokens_equal,
    utcnow,
    validate_password_policy,
    verify_and_update_password,
    verify_password,
    verify_totp,
)
from app.core.security.crypto import decrypt_str, encrypt_str
from app.db.models import RefreshToken, RoleEnum, User
from app.db.models_security import LoginEvent
from app.db.session import get_db

router = APIRouter(prefix="/auth", tags=["auth"])

GENERIC_LOGIN_ERROR = "Invalid credentials"
_TAB_RE = re.compile(r"^[A-Za-z0-9_-]{8,48}$")
CSRF_COOKIE = "tm_csrf"
RT_COOKIE_PREFIX = "tm_rt_"


# ── Schemas ───────────────────────────────────────────────────────────────────

class TokenResponse(BaseModel):
    access_token:         str
    refresh_token:        str
    token_type:           str = "bearer"
    voice_registered:     bool
    role:                 str
    expires_in:           int | None = None
    session_id:           str | None = None
    must_change_password: bool = False
    mfa_setup_required:   bool = False
    mfa_grace_until:      str | None = None
    refresh_in_cookie:    bool = False


class RefreshRequest(BaseModel):
    refresh_token: str | None = None
    device_id:     str | None = None


class LogoutRequest(BaseModel):
    refresh_token: str | None = None
    scope:         str | None = None


class StepUpRequest(BaseModel):
    method: str
    code:   str


class RegisterRequest(BaseModel):
    username:   str
    email:      EmailStr
    full_name:  str
    password:   str
    role:       RoleEnum = RoleEnum.employee
    department: str | None = None
    teams_id:   str | None = None
    require_password_change: bool = False

    @field_validator("username")
    @classmethod
    def username_clean(cls, v: str) -> str:
        v = v.strip().lower()
        if len(v) < 3:
            raise ValueError("Username must be at least 3 characters.")
        return v


class MeResponse(BaseModel):
    id:                   str
    username:             str
    email:                str
    full_name:            str
    role:                 str
    department:           str | None
    teams_id:             str | None = None
    voice_registered:     bool
    enrollment_step:      int
    totp_enabled:         bool
    non_voice_method:     str | None
    voice_frozen:         bool = False
    is_active:            bool = True
    has_pin:              bool = False
    streak_count:         int = 0
    longest_streak:       int = 0
    streak_opt_in:        bool = True
    mood_opt_in:          bool = True
    current_mood:         str | None = None
    on_leave:             bool = False
    weekly_self_review:   str | None = None
    theme_pref:           str = "system"
    density_pref:         str = "comfortable"
    must_change_password: bool = False
    mfa_required:         bool = False
    mfa_setup_overdue:    bool = False
    mfa_grace_until:      str | None = None
    password_changed_at:  str | None = None
    created_at:           str | None = None
    last_login_at:        str | None = None


class ProfileUpdateRequest(BaseModel):
    full_name:          str | None = None
    email:              EmailStr | None = None
    department:         str | None = None
    teams_id:           str | None = None
    streak_opt_in:      bool | None = None
    mood_opt_in:        bool | None = None
    current_mood:       str | None = None
    on_leave:           bool | None = None
    weekly_self_review: str | None = None
    theme_pref:         str | None = None
    density_pref:       str | None = None


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password:     str


class TotpVerifyBody(BaseModel):
    code: str


class PasswordConfirmBody(BaseModel):
    password: str


class PinSetupBody(BaseModel):
    password: str
    pin:      str


# ── Session helpers ───────────────────────────────────────────────────────────

def _is_web_client(request: Request) -> bool:
    return (request.headers.get("x-tm-client") or "").lower() == "web"


def _tab_id(request: Request) -> str:
    tab = request.headers.get("x-tm-tab") or ""
    return tab if _TAB_RE.match(tab) else "default"


def _cookie_secure(request: Request) -> bool:
    mode = str(get_config().get("auth", {}).get("cookie_secure", "auto")).lower()
    if mode in ("always", "true"):
        return True
    if mode in ("never", "false"):
        return False
    host = (request.url.hostname or "").lower()
    return request.url.scheme == "https" or host in ("localhost", "127.0.0.1", "::1")


def _set_session_cookies(response: Response, request: Request, refresh_token: str, max_age: int) -> None:
    secure = _cookie_secure(request)
    response.set_cookie(
        RT_COOKIE_PREFIX + _tab_id(request),
        refresh_token,
        max_age=max_age,
        path="/auth",
        httponly=True,
        secure=secure,
        samesite="strict",
    )
    csrf = request.cookies.get(CSRF_COOKIE) or uuid.uuid4().hex + uuid.uuid4().hex
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=max_age,
        path="/",
        httponly=False,
        secure=secure,
        samesite="strict",
    )


def _clear_session_cookies(response: Response, request: Request) -> None:
    response.delete_cookie(RT_COOKIE_PREFIX + _tab_id(request), path="/auth")


def _require_csrf(request: Request) -> None:
    cookie = request.cookies.get(CSRF_COOKIE)
    header = request.headers.get("x-csrf-token")
    if not cookie or not header or not tokens_equal(cookie, header):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


def _cookie_refresh_token(request: Request) -> str | None:
    return request.cookies.get(RT_COOKIE_PREFIX + _tab_id(request))


async def _log_login_event(db: AsyncSession, request: Request, user_id: str | None, success: bool, reason: str) -> None:
    ip, ua = client_meta(request)
    db.add(LoginEvent(user_id=user_id, success=success, reason=reason, ip_address=ip, user_agent=ua))


async def _issue_session(
    db: AsyncSession,
    user: User,
    request: Request,
    *,
    mfa_verified: bool,
    via_cookie: bool,
    session_id: str | None = None,
    absolute_expires_at: datetime | None = None,
    step_up_at: datetime | None = None,
    device_id: str | None = None,
) -> tuple[str, str, str, int]:
    now = utcnow()
    sid = session_id or str(uuid.uuid4())
    absolute = absolute_expires_at or (now + timedelta(hours=get_absolute_session_hours()))
    rt_expires = min(now + timedelta(days=get_refresh_expire_days()), ensure_utc(absolute))
    refresh_token = create_refresh_token_str()
    ip, ua = client_meta(request)
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_token(refresh_token),
            device_id=device_id,
            expires_at=rt_expires,
            session_id=sid,
            user_agent=ua,
            ip_address=ip,
            last_used_at=now,
            absolute_expires_at=absolute,
            mfa_verified=mfa_verified,
            via_cookie=via_cookie,
            step_up_at=step_up_at,
        )
    )
    amr = ["pwd"] + (["otp"] if mfa_verified else [])
    access = create_access_token(
        user.id,
        user.role.value,
        device_id,
        token_version=int(getattr(user, "token_version", 1) or 1),
        sid=sid,
        amr=amr,
        auth_time=now,
        step_up_at=step_up_at,
    )
    max_age = max(60, int((rt_expires - now).total_seconds()))
    return access, refresh_token, sid, max_age


async def _revoke_session_family(db: AsyncSession, session_id: str, reason: str) -> int:
    rows = (
        await db.execute(
            select(RefreshToken).where(RefreshToken.session_id == session_id, RefreshToken.revoked == False)  # noqa: E712
        )
    ).scalars().all()
    for r in rows:
        r.revoked = True
        r.revoked_at = utcnow()
        r.revoke_reason = reason
    return len(rows)


async def _revoke_all_user_sessions(db: AsyncSession, user: User) -> None:
    user.token_version = int(getattr(user, "token_version", 1) or 1) + 1
    rows = (
        await db.execute(select(RefreshToken).where(RefreshToken.user_id == user.id, RefreshToken.revoked == False))  # noqa: E712
    ).scalars().all()
    for row in rows:
        row.revoked = True
        row.revoked_at = utcnow()
        row.revoke_reason = row.revoke_reason or "logout_all"


def _token_response(
    request: Request,
    response: Response,
    user: User,
    access: str,
    refresh_token: str,
    sid: str,
    max_age: int,
) -> TokenResponse:
    web = _is_web_client(request)
    if web:
        _set_session_cookies(response, request, refresh_token, max_age)
    grace = ensure_utc(getattr(user, "mfa_grace_until", None))
    return TokenResponse(
        access_token=access,
        refresh_token="" if web else refresh_token,
        voice_registered=bool(user.voice_registered or user.non_voice_method),
        role=user.role.value,
        expires_in=int(get_config()["auth"]["access_token_expire_minutes"]) * 60,
        session_id=sid,
        must_change_password=bool(getattr(user, "must_change_password", False)),
        mfa_setup_required=bool(mfa_required_for(user) and not user.totp_enabled),
        mfa_grace_until=grace.isoformat() if grace else None,
        refresh_in_cookie=web,
    )


def _me_response(u: User) -> MeResponse:
    return MeResponse(
        id=u.id,
        username=u.username,
        email=u.email,
        full_name=u.full_name,
        role=u.role.value,
        department=u.department,
        teams_id=getattr(u, "teams_id", None),
        voice_registered=u.voice_registered,
        enrollment_step=u.enrollment_step,
        totp_enabled=bool(u.totp_enabled),
        non_voice_method=u.non_voice_method,
        voice_frozen=bool(u.voice_frozen),
        is_active=bool(u.is_active),
        has_pin=bool(u.pin_hash),
        streak_count=int(getattr(u, "streak_count", 0) or 0),
        longest_streak=int(getattr(u, "longest_streak", 0) or 0),
        streak_opt_in=bool(getattr(u, "streak_opt_in", True)),
        mood_opt_in=bool(getattr(u, "mood_opt_in", True)),
        current_mood=getattr(u, "current_mood", None),
        on_leave=bool(getattr(u, "on_leave", False)),
        weekly_self_review=getattr(u, "weekly_self_review", None),
        theme_pref=(getattr(u, "theme_pref", None) or "system"),
        density_pref=(getattr(u, "density_pref", None) or "comfortable"),
        must_change_password=bool(getattr(u, "must_change_password", False)),
        mfa_required=mfa_required_for(u),
        mfa_setup_overdue=mfa_setup_overdue(u),
        mfa_grace_until=(ensure_utc(u.mfa_grace_until).isoformat() if getattr(u, "mfa_grace_until", None) else None),
        password_changed_at=(ensure_utc(u.password_changed_at).isoformat() if getattr(u, "password_changed_at", None) else None),
        created_at=u.created_at.isoformat() if u.created_at else None,
        last_login_at=u.last_login_at.isoformat() if u.last_login_at else None,
    )


# ── Login ─────────────────────────────────────────────────────────────────────

@router.post("/login", response_model=TokenResponse)
async def login(
    request: Request,
    response: Response,
    form: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    ip = request.client.host if request.client else "unknown"
    username = (form.username or "").strip().lower()[:64]
    ratelimit.enforce(request, "login_ip")
    ratelimit.enforce(request, "login_user", subject=f"{ip}:{username}")

    result = await db.execute(select(User).where(User.username == username))
    user: User | None = result.scalar_one_or_none()

    if not user or not user.is_active:
        burn_dummy_verify(form.password)
        await _log_login_event(db, request, user.id if user else None, False, "inactive" if user else "unknown_user")
        await write_audit(
            db,
            "login_failed",
            target_id=user.id if user else None,
            request=request,
            details={"reason": "inactive" if user else "unknown_user"},
        )
        await db.commit()
        await asyncio.sleep(failed_attempt_delay(1))
        raise HTTPException(status_code=401, detail=GENERIC_LOGIN_ERROR)

    if is_locked(user):
        burn_dummy_verify(form.password)
        await _log_login_event(db, request, user.id, False, "locked")
        await write_audit(db, "login_blocked_locked", target_id=user.id, request=request)
        await db.commit()
        raise HTTPException(status_code=429, detail="Account locked. Try again later.")

    ok, new_hash = verify_and_update_password(form.password, user.hashed_password)
    if not ok:
        user = record_failed_login(user)
        await _log_login_event(db, request, user.id, False, "bad_password")
        await write_audit(db, "login_failed", target_id=user.id, request=request, details={"reason": "bad_password"})
        await db.commit()
        await asyncio.sleep(failed_attempt_delay(int(user.failed_login_count or 0)))
        raise HTTPException(status_code=401, detail=GENERIC_LOGIN_ERROR)

    mfa_verified = False
    two_factor_login = bool(get_config().get("auth", {}).get("two_factor_login_enabled", False))
    if two_factor_login and user.totp_enabled and user.totp_secret:
        raw_form = await request.form()
        code = (raw_form.get("totp_code") or request.headers.get("x-totp-code") or "").strip()
        if not code:
            await _log_login_event(db, request, user.id, False, "mfa_required")
            await db.commit()
            raise HTTPException(status_code=401, detail="Two-factor code required.", headers={"X-TM-MFA": "required"})
        if not verify_totp(decrypt_str(user.totp_secret), code):
            user = record_failed_login(user)
            await _log_login_event(db, request, user.id, False, "mfa_bad")
            await write_audit(db, "login_failed", target_id=user.id, request=request, details={"reason": "mfa_bad"})
            await db.commit()
            await asyncio.sleep(failed_attempt_delay(int(user.failed_login_count or 0)))
            raise HTTPException(status_code=401, detail="Invalid two-factor code.", headers={"X-TM-MFA": "required"})
        mfa_verified = True

    if new_hash:
        user.hashed_password = new_hash
    user = reset_failed_login(user)
    ensure_mfa_grace(user)
    device_id = request.headers.get("X-Device-Id")
    now = utcnow()
    access_token, refresh_token, sid, max_age = await _issue_session(
        db,
        user,
        request,
        mfa_verified=mfa_verified,
        via_cookie=_is_web_client(request),
        step_up_at=now,
        device_id=device_id,
    )
    await _log_login_event(db, request, user.id, True, "ok")
    await write_audit(
        db,
        "login_success",
        actor_id=user.id,
        request=request,
        details={"mfa": mfa_verified, "rehashed": bool(new_hash), "client": "web" if _is_web_client(request) else "api"},
    )
    await db.commit()
    return _token_response(request, response, user, access_token, refresh_token, sid, max_age)


# ── Refresh ───────────────────────────────────────────────────────────────────

@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    body: RefreshRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    presented = body.refresh_token if body and body.refresh_token else None
    via_cookie = False
    if not presented:
        presented = _cookie_refresh_token(request)
        via_cookie = True
        if presented:
            _require_csrf(request)
    if not presented:
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")

    token_hash = hash_token(presented)
    rt: RefreshToken | None = (
        await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    ).scalar_one_or_none()
    if rt is not None and rt.revoked:
        if rt.revoke_reason == "rotated" and rt.session_id:
            await _revoke_session_family(db, rt.session_id, "reuse_detected")
            await write_audit(db, "refresh_token_reuse_detected", target_id=rt.user_id, request=request)
            await db.commit()
        if via_cookie:
            _clear_session_cookies(response, request)
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")

    now = utcnow()
    if not rt or ensure_utc(rt.expires_at) < now or (rt.absolute_expires_at and ensure_utc(rt.absolute_expires_at) < now):
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")

    user: User | None = (await db.execute(select(User).where(User.id == rt.user_id))).scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User inactive")

    rt.revoked = True
    rt.revoked_at = now
    rt.revoke_reason = "rotated"
    step_up_at = ensure_utc(rt.step_up_at)
    if step_up_at and (now - step_up_at) > timedelta(minutes=step_up_window_minutes()):
        step_up_at = None
    device_id = (body.device_id if body else None) or rt.device_id
    access, new_rt, sid, max_age = await _issue_session(
        db,
        user,
        request,
        mfa_verified=bool(rt.mfa_verified),
        via_cookie=via_cookie or bool(rt.via_cookie),
        session_id=rt.session_id,
        absolute_expires_at=ensure_utc(rt.absolute_expires_at),
        step_up_at=step_up_at,
        device_id=device_id,
    )
    await db.commit()
    return _token_response(request, response, user, access, new_rt, sid, max_age)


# ── Logout ────────────────────────────────────────────────────────────────────

@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    body: LogoutRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    presented = body.refresh_token if body and body.refresh_token else _cookie_refresh_token(request)
    if (body is None or not body.refresh_token) and _cookie_refresh_token(request):
        _require_csrf(request)
    sid = (getattr(request.state, "token_payload", {}) or {}).get("sid")
    if presented:
        rt = (
            await db.execute(select(RefreshToken).where(RefreshToken.token_hash == hash_token(presented)))
        ).scalar_one_or_none()
        if rt and rt.user_id == current_user.id:
            rt.revoked = True
            rt.revoked_at = utcnow()
            rt.revoke_reason = "logout"
            sid = sid or rt.session_id
    scope = (body.scope if body else None) or "all"
    if scope == "device" and sid:
        await _revoke_session_family(db, sid, "logout")
    else:
        await _revoke_all_user_sessions(db, current_user)
    await write_audit(db, "logout", actor_id=current_user.id, request=request, details={"scope": scope})
    await db.commit()
    _clear_session_cookies(response, request)
    return {"detail": "Logged out"}


# ── Me & Self-Service Profile / Security ──────────────────────────────────────

@router.get("/me", response_model=MeResponse)
async def me(current_user: User = Depends(get_current_user)):
    return _me_response(current_user)


@router.patch("/me", response_model=MeResponse)
async def update_me(
    request: Request,
    body: ProfileUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    changed: dict = {}
    if body.full_name is not None:
        clean_name = body.full_name.strip()
        if len(clean_name) < 2:
            raise HTTPException(status_code=422, detail="Full name must be at least 2 characters.")
        if clean_name != current_user.full_name:
            current_user.full_name = clean_name
            changed["full_name"] = clean_name

    if body.email is not None:
        clean_email = str(body.email).strip().lower()
        if clean_email != (current_user.email or "").lower():
            await ensure_unique_user_identity(db, email=clean_email, exclude_user_id=current_user.id)
            current_user.email = clean_email
            changed["email"] = clean_email

    if body.department is not None:
        clean_dept = body.department.strip() or None
        if clean_dept != current_user.department:
            current_user.department = clean_dept
            changed["department"] = clean_dept

    if body.teams_id is not None:
        clean_tid = body.teams_id.strip() or None
        if clean_tid != getattr(current_user, "teams_id", None):
            current_user.teams_id = clean_tid
            changed["teams_id"] = clean_tid

    if body.streak_opt_in is not None:
        current_user.streak_opt_in = body.streak_opt_in
        changed["streak_opt_in"] = body.streak_opt_in

    if body.mood_opt_in is not None:
        current_user.mood_opt_in = body.mood_opt_in
        changed["mood_opt_in"] = body.mood_opt_in

    if body.current_mood is not None:
        mood_val = body.current_mood.strip() or None
        if mood_val and mood_val not in ("Great", "Steady", "Stressed", "Blocked"):
            raise HTTPException(status_code=422, detail="Mood must be Great, Steady, Stressed, or Blocked.")
        current_user.current_mood = mood_val
        changed["current_mood"] = mood_val

    if body.on_leave is not None:
        current_user.on_leave = body.on_leave
        changed["on_leave"] = body.on_leave

    if body.weekly_self_review is not None:
        current_user.weekly_self_review = body.weekly_self_review.strip() or None
        changed["weekly_self_review_updated"] = True

    if body.theme_pref is not None:
        if body.theme_pref not in ("light", "dark", "system"):
            raise HTTPException(status_code=422, detail="theme_pref must be light, dark or system.")
        if body.theme_pref != getattr(current_user, "theme_pref", "system"):
            current_user.theme_pref = body.theme_pref
            changed["theme_pref"] = body.theme_pref

    if body.density_pref is not None:
        if body.density_pref not in ("comfortable", "compact"):
            raise HTTPException(status_code=422, detail="density_pref must be comfortable or compact.")
        if body.density_pref != getattr(current_user, "density_pref", "comfortable"):
            current_user.density_pref = body.density_pref
            changed["density_pref"] = body.density_pref

    if changed:
        await write_audit(
            db,
            "profile_updated",
            actor_id=current_user.id,
            target_id=current_user.id,
            details=changed,
            request=request,
        )
        await db.commit()
        await db.refresh(current_user)
    return _me_response(current_user)


@router.post("/change-password")
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not verify_password(body.current_password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")
    if body.current_password == body.new_password:
        raise HTTPException(status_code=422, detail="New password must differ from current password.")
    errors = validate_password_policy(body.new_password, username=current_user.username, email=current_user.email)
    if errors:
        raise HTTPException(status_code=422, detail=errors)

    current_user.hashed_password = hash_password(body.new_password)
    current_user.must_change_password = False
    current_user.password_changed_at = utcnow()
    await _revoke_all_user_sessions(db, current_user)
    await write_audit(db, "password_changed", actor_id=current_user.id, target_id=current_user.id, request=request)
    await db.commit()
    return {"detail": "Password updated successfully."}


@router.post("/totp/setup")
async def setup_totp(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    secret = generate_totp_secret()
    current_user.totp_secret = encrypt_str(secret)
    await write_audit(db, "totp_setup_initiated", actor_id=current_user.id, target_id=current_user.id, request=request)
    await db.commit()
    return {
        "secret": secret,
        "totp_uri": get_totp_uri(secret, current_user.username),
        "note": "Add this secret to your authenticator app, then verify with a 6-digit code to enable 2FA.",
    }


@router.post("/totp/enable")
async def enable_totp(
    request: Request,
    body: TotpVerifyBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.totp_secret:
        raise HTTPException(status_code=400, detail="Run TOTP setup first.")
    secret = decrypt_str(current_user.totp_secret)
    if not verify_totp(secret, body.code.strip()):
        raise HTTPException(status_code=422, detail="Invalid 6-digit authenticator code.")
    current_user.totp_enabled = True
    current_user.mfa_grace_until = None
    await write_audit(db, "totp_enabled", actor_id=current_user.id, target_id=current_user.id, request=request)
    await db.commit()
    return {"detail": "Two-factor authentication enabled.", "totp_enabled": True}


@router.post("/totp/disable")
async def disable_totp(
    request: Request,
    body: PasswordConfirmBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not verify_password(body.password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid password.")
    current_user.totp_enabled = False
    current_user.totp_secret = None
    if current_user.non_voice_method == "totp":
        current_user.non_voice_method = None
    ensure_mfa_grace(current_user)
    await write_audit(db, "totp_disabled", actor_id=current_user.id, target_id=current_user.id, request=request)
    await db.commit()
    return {"detail": "Two-factor authentication disabled.", "totp_enabled": False}


@router.post("/pin/setup")
async def setup_attendance_pin(
    request: Request,
    body: PinSetupBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not verify_password(body.password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid password.")
    clean_pin = body.pin.strip()
    if not clean_pin.isdigit() or not (6 <= len(clean_pin) <= 12):
        raise HTTPException(status_code=422, detail="PIN must be 6 to 12 digits.")
    current_user.pin_hash = hash_password(clean_pin)
    await write_audit(db, "attendance_pin_updated", actor_id=current_user.id, target_id=current_user.id, request=request)
    await db.commit()
    return {"detail": "Fallback verification PIN saved.", "has_pin": True}


# ── Register ──────────────────────────────────────────────────────────────────

@router.post("/register", status_code=201)
async def register(
    request: Request,
    body: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role == RoleEnum.admin:
        pass
    elif current_user.role == RoleEnum.manager and body.role in (RoleEnum.employee, RoleEnum.sub_manager):
        pass
    else:
        raise HTTPException(status_code=403, detail="Insufficient permissions to create this role")

    clean_un, clean_email = await ensure_unique_user_identity(
        db,
        username=body.username,
        email=str(body.email),
    )
    errors = validate_password_policy(body.password, username=clean_un, email=clean_email)
    if errors:
        raise HTTPException(status_code=422, detail=errors)

    new_user = User(
        username=clean_un,
        email=clean_email,
        full_name=body.full_name.strip(),
        hashed_password=hash_password(body.password),
        role=body.role,
        department=body.department,
        teams_id=(body.teams_id.strip() if body.teams_id else None),
        must_change_password=bool(body.require_password_change),
        password_changed_at=utcnow(),
    )
    ensure_mfa_grace(new_user)
    db.add(new_user)
    await write_audit(
        db,
        "user_created",
        actor_id=current_user.id,
        target_id=new_user.id,
        details={"username": clean_un, "role": body.role.value},
        request=request,
    )
    await db.commit()
    return {"id": new_user.id, "username": new_user.username}


# ── Policy, Per-Device Sessions, & Step-Up ────────────────────────────────────

@router.get("/policy")
async def auth_policy():
    a = get_config().get("auth", {})
    return {
        "password_min_length": int(a.get("password_min_length", 8)),
        "password_max_length": int(a.get("password_max_length", 128)),
        "require_upper": bool(a.get("password_require_upper", True)),
        "require_digit": bool(a.get("password_require_digit", True)),
        "require_special": bool(a.get("password_require_special", True)),
        "blocks_breached_passwords": bool(a.get("password_block_breached", True)),
        "mfa_required_roles": list(a.get("mfa_required_roles", [])),
        "idle_lock_minutes": int(a.get("idle_lock_minutes", 15)),
        "absolute_session_hours": int(a.get("absolute_session_hours", 12)),
        "step_up_window_minutes": int(a.get("step_up_window_minutes", 10)),
    }


def _session_rows_to_list(rows: list[RefreshToken], current_sid: str | None) -> list[dict]:
    latest: dict[str, RefreshToken] = {}
    for r in rows:
        key = r.session_id or r.id
        prev = latest.get(key)
        if prev is None or ensure_utc(r.created_at or utcnow()) > ensure_utc(prev.created_at or utcnow()):
            latest[key] = r
    out = []
    for key, r in latest.items():
        out.append({
            "session_id": key,
            "current": key == current_sid,
            "user_agent": r.user_agent,
            "ip_address": r.ip_address,
            "created_at": ensure_utc(r.created_at).isoformat() if r.created_at else None,
            "last_used_at": ensure_utc(r.last_used_at).isoformat() if r.last_used_at else None,
            "expires_at": ensure_utc(r.expires_at).isoformat() if r.expires_at else None,
            "absolute_expires_at": ensure_utc(r.absolute_expires_at).isoformat() if r.absolute_expires_at else None,
            "mfa_verified": bool(r.mfa_verified),
            "client": "web" if r.via_cookie else "api",
        })
    out.sort(key=lambda d: d["last_used_at"] or "", reverse=True)
    return out


@router.get("/sessions")
async def list_my_sessions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    now = utcnow()
    rows = (
        await db.execute(
            select(RefreshToken).where(RefreshToken.user_id == current_user.id, RefreshToken.revoked == False)  # noqa: E712
        )
    ).scalars().all()
    rows = [r for r in rows if ensure_utc(r.expires_at) > now]
    sid = (getattr(request.state, "token_payload", {}) or {}).get("sid")
    return {"items": _session_rows_to_list(rows, sid)}


@router.delete("/sessions/{session_id}")
async def revoke_my_session(
    session_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rows = (
        await db.execute(
            select(RefreshToken).where(
                RefreshToken.user_id == current_user.id,
                (RefreshToken.session_id == session_id) | (RefreshToken.id == session_id),
            )
        )
    ).scalars().all()
    if not rows:
        raise HTTPException(status_code=404, detail="Session not found")
    for r in rows:
        if not r.revoked:
            r.revoked, r.revoked_at, r.revoke_reason = True, utcnow(), "remote_revoke"
    await write_audit(db, "session_revoked", actor_id=current_user.id, target_id=current_user.id, request=request)
    await db.commit()
    return {"detail": "Session revoked", "session_id": session_id}


@router.post("/sessions/revoke-others")
async def revoke_other_sessions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    sid = (getattr(request.state, "token_payload", {}) or {}).get("sid")
    rows = (
        await db.execute(
            select(RefreshToken).where(RefreshToken.user_id == current_user.id, RefreshToken.revoked == False)  # noqa: E712
        )
    ).scalars().all()
    n = 0
    for r in rows:
        if sid is None or r.session_id != sid:
            r.revoked, r.revoked_at, r.revoke_reason = True, utcnow(), "revoke_others"
            n += 1
    await write_audit(db, "sessions_revoked_others", actor_id=current_user.id, request=request, details={"count": n})
    await db.commit()
    return {"detail": f"Signed out {n} other session(s).", "revoked": n}


@router.post("/step-up", response_model=TokenResponse)
async def step_up(
    body: StepUpRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    ratelimit.enforce(request, "step_up", subject=current_user.id)
    method = (body.method or "").lower()
    ok = False
    if method == "totp" and current_user.totp_enabled and current_user.totp_secret:
        ok = verify_totp(decrypt_str(current_user.totp_secret), body.code)
    elif method == "pin" and current_user.pin_hash:
        ok = verify_password(body.code, current_user.pin_hash)
    elif method == "password" and not current_user.totp_enabled and not current_user.pin_hash:
        ok = verify_password(body.code, current_user.hashed_password)
    if not ok:
        await write_audit(db, "step_up_failed", actor_id=current_user.id, request=request, details={"method": method})
        await db.commit()
        await asyncio.sleep(0.5)
        raise HTTPException(status_code=401, detail="Verification failed.", headers={"X-TM-Step-Up": "required"})
    now = utcnow()
    sid = (getattr(request.state, "token_payload", {}) or {}).get("sid")
    if sid:
        rows = (
            await db.execute(select(RefreshToken).where(RefreshToken.session_id == sid, RefreshToken.revoked == False))  # noqa: E712
        ).scalars().all()
        for r in rows:
            r.step_up_at = now
    access = create_access_token(
        current_user.id,
        current_user.role.value,
        None,
        token_version=int(current_user.token_version or 1),
        sid=sid,
        amr=["pwd", method],
        auth_time=now,
        step_up_at=now,
    )
    await write_audit(db, "step_up_success", actor_id=current_user.id, request=request, details={"method": method})
    await db.commit()
    return TokenResponse(
        access_token=access,
        refresh_token="",
        voice_registered=bool(current_user.voice_registered or current_user.non_voice_method),
        role=current_user.role.value,
        session_id=sid,
        expires_in=int(get_config()["auth"]["access_token_expire_minutes"]) * 60,
        refresh_in_cookie=_is_web_client(request),
    )
