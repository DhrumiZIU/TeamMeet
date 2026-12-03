"""
app/core/security/auth.py
JWT creation/validation, Argon2id+bcrypt hashing, progressive lockout, TOTP,
per-device session checks, step-up verification & RBAC scoping.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

import pyotp
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.db.models import RefreshToken, RoleEnum, User
from app.db.session import get_db


def _cfg():
    return get_config()


def _auth_cfg() -> dict:
    return _cfg().get("auth", {})


def _secret_key() -> str:
    return os.environ.get(_cfg()["app"]["secret_key_env"], "CHANGE_ME_IN_PRODUCTION_ENV")


ALGORITHM = "HS256"

pwd_ctx = CryptContext(
    schemes=["argon2", "bcrypt"],
    deprecated=["bcrypt"],
    argon2__type="ID",
    argon2__memory_cost=19456,
    argon2__time_cost=2,
    argon2__parallelism=1,
)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")

_GATE_ALLOWLIST = (
    "/auth/me", "/auth/change-password", "/auth/logout", "/auth/totp/setup", "/auth/totp/enable",
    "/auth/sessions", "/auth/policy", "/live/ticket",
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite returns timezone-naive datetimes; normalize to UTC before comparisons."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_password(plain: str) -> str:
    return pwd_ctx.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return pwd_ctx.verify(plain, hashed)
    except (ValueError, TypeError):
        return False


def verify_and_update_password(plain: str, hashed: str) -> tuple[bool, Optional[str]]:
    """Verify, and return a new Argon2id hash when the stored hash is legacy bcrypt."""
    try:
        return pwd_ctx.verify_and_update(plain, hashed)
    except (ValueError, TypeError):
        return False, None


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return pwd_ctx.hash(secrets.token_urlsafe(24))


def burn_dummy_verify(plain: str) -> None:
    """Spend constant time on unknown usernames to prevent timing enumeration."""
    verify_password(plain or "x", _dummy_hash())


@lru_cache(maxsize=1)
def _common_passwords() -> frozenset[str]:
    path = Path(__file__).parent / "data" / "common_passwords.txt.gz"
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="ignore") as f:
            return frozenset(line.strip().lower() for line in f if line.strip())
    except OSError:
        return frozenset()


def is_breached_password(password: str) -> bool:
    return password.strip().lower() in _common_passwords()


def validate_password_policy(password: str, username: Optional[str] = None, email: Optional[str] = None) -> list[str]:
    """Returns a list of violation messages; empty list = OK."""
    auth_cfg = _auth_cfg()
    errors = []
    min_len = int(auth_cfg["password_min_length"])
    max_len = int(auth_cfg.get("password_max_length", 128))
    if len(password) < min_len:
        errors.append(f"Password must be at least {min_len} characters.")
    if len(password) > max_len:
        errors.append(f"Password must be at most {max_len} characters.")
    if auth_cfg.get("password_require_upper") and not any(c.isupper() for c in password):
        errors.append("Password must contain at least one uppercase letter.")
    if auth_cfg.get("password_require_digit") and not any(c.isdigit() for c in password):
        errors.append("Password must contain at least one digit.")
    if auth_cfg.get("password_require_special") and not any(c in "!@#$%^&*()-_=+[]{}|;:',.<>?/~`\"\\" for c in password):
        errors.append("Password must contain at least one special character.")
    if auth_cfg.get("password_block_breached", False) and is_breached_password(password):
        errors.append("This password appears in a list of commonly breached passwords. Choose another.")
    lowered = password.lower()
    if username and len(username) >= 3 and username.lower() in lowered:
        errors.append("Password must not contain your username.")
    if email and "@" in email:
        local = email.split("@", 1)[0].lower()
        if len(local) >= 4 and local in lowered:
            errors.append("Password must not contain your email name.")
    return errors


def generate_strong_password(length: int = 20) -> str:
    alphabet_sets = ["ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789", "!@#$%^&*-_=+"]
    while True:
        chars = [secrets.choice(s) for s in alphabet_sets]
        pool = "".join(alphabet_sets)
        chars += [secrets.choice(pool) for _ in range(length - len(chars))]
        secrets.SystemRandom().shuffle(chars)
        pw = "".join(chars)
        if not validate_password_policy(pw):
            return pw


def create_access_token(
    user_id: str,
    role: str,
    device_id: Optional[str] = None,
    token_version: int = 1,
    sid: Optional[str] = None,
    amr: Optional[Iterable[str]] = None,
    auth_time: Optional[datetime] = None,
    step_up_at: Optional[datetime] = None,
) -> str:
    exp_m = int(_auth_cfg()["access_token_expire_minutes"])
    now = utcnow()
    payload = {
        "sub": user_id,
        "role": role,
        "device_id": device_id,
        "tv": int(token_version),
        "exp": now + timedelta(minutes=exp_m),
        "iat": now,
        "type": "access",
        "jti": secrets.token_hex(8),
    }
    if sid:
        payload["sid"] = sid
    if amr:
        payload["amr"] = list(amr)
    if auth_time:
        payload["auth_time"] = int(auth_time.timestamp())
    if step_up_at:
        payload["sut"] = int(step_up_at.timestamp())
    return jwt.encode(payload, _secret_key(), algorithm=ALGORITHM)


def create_refresh_token_str() -> str:
    return secrets.token_urlsafe(64)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def tokens_equal(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


def decode_access_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, _secret_key(), algorithms=[ALGORITHM])
        if payload.get("type") != "access":
            raise JWTError("Wrong token type")
        return payload
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def is_locked(user: User) -> bool:
    locked_until = ensure_utc(user.locked_until)
    return bool(locked_until and locked_until > utcnow())


def lockout_duration(lockout_count: int) -> timedelta:
    base = int(_auth_cfg()["lockout_minutes"])
    cap = int(_auth_cfg().get("lockout_max_minutes", 24 * 60))
    return timedelta(minutes=min(cap, base * (2 ** max(0, lockout_count))))


def failed_attempt_delay(failed_count: int) -> float:
    if failed_count <= 0:
        return 0.0
    return min(float(_auth_cfg().get("failed_delay_max_seconds", 0.5)), 0.1 * (2 ** (failed_count - 1)))


def record_failed_login(user: User) -> User:
    auth_cfg = _auth_cfg()
    user.failed_login_count = int(user.failed_login_count or 0) + 1
    user.last_failed_login_at = utcnow()
    if user.failed_login_count >= int(auth_cfg["max_login_failures"]):
        user.locked_until = utcnow() + lockout_duration(int(getattr(user, "lockout_count", 0) or 0))
        user.lockout_count = int(getattr(user, "lockout_count", 0) or 0) + 1
        user.failed_login_count = 0
    return user


def get_refresh_expire_days() -> int:
    return int(_auth_cfg()["refresh_token_expire_days"])


def get_absolute_session_hours() -> int:
    return int(_auth_cfg().get("absolute_session_hours", 12))


def reset_failed_login(user: User) -> User:
    user.failed_login_count = 0
    user.locked_until = None
    user.lockout_count = 0
    user.last_login_at = utcnow()
    return user


def generate_totp_secret() -> str:
    return pyotp.random_base32()


def get_totp_uri(secret: str, username: str) -> str:
    return pyotp.totp.TOTP(secret).provisioning_uri(name=username, issuer_name="TaskMeet")


def verify_totp(secret: str, code: str) -> bool:
    totp = pyotp.TOTP(secret)
    return totp.verify((code or "").strip(), valid_window=1)


def mfa_required_for(user: User) -> bool:
    roles = _auth_cfg().get("mfa_required_roles", [])
    return user.role.value in roles


def mfa_setup_overdue(user: User) -> bool:
    if not mfa_required_for(user) or user.totp_enabled:
        return False
    grace = ensure_utc(getattr(user, "mfa_grace_until", None))
    return grace is not None and grace < utcnow()


def ensure_mfa_grace(user: User) -> None:
    if mfa_required_for(user) and not user.totp_enabled and getattr(user, "mfa_grace_until", None) is None:
        user.mfa_grace_until = utcnow() + timedelta(hours=int(_auth_cfg().get("mfa_grace_hours", 72)))


def stateless_sessions_enabled() -> bool:
    """
    True when sessions must be validated from the token alone.

    Set by a deployment whose instances do not share a database -- a Vercel
    serverless function falling back to per-instance /tmp SQLite. There, the
    refresh_tokens row written by the instance that handled the login does not
    exist on the instance serving the next request, so the sid check below
    would reject a perfectly valid token and bounce the user to the sign-in
    page on their first authenticated call.

    The token is still verified in full: signature, expiry and token_version
    are all enforced. What is lost is revoking a session before its access
    token expires, so this must stay off wherever a shared database exists.
    """
    return os.environ.get("VM_STATELESS_SESSIONS", "").strip().lower() in ("1", "true", "yes")


async def _session_active(db: AsyncSession, sid: str) -> bool:
    row = (await db.execute(
        select(RefreshToken.id).where(RefreshToken.session_id == sid, RefreshToken.revoked == False).limit(1)  # noqa: E712
    )).scalar_one_or_none()
    return row is not None


async def get_current_user(
    request: Request,
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    payload = decode_access_token(token)
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    if int(payload.get("tv", 1)) != int(getattr(user, "token_version", 1) or 1):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or logged out — please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    sid = payload.get("sid")
    if sid and not stateless_sessions_enabled() and not await _session_active(db, sid):
        raise HTTPException(
            status_code=401,
            detail="Session revoked — please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.token_payload = payload
    request.state.user_id = user.id
    request.state.user_role = user.role

    path = request.url.path
    gated = not any(path == p or path.startswith(p + "/") for p in _GATE_ALLOWLIST)
    if gated and getattr(user, "must_change_password", False):
        raise HTTPException(
            status_code=403,
            detail="Password change required before continuing.",
            headers={"X-TM-Action-Required": "change-password"},
        )
    if gated and mfa_setup_overdue(user):
        raise HTTPException(
            status_code=403,
            detail="Two-factor authentication must be set up for your role.",
            headers={"X-TM-Action-Required": "mfa-setup"},
        )
    return user


async def require_enrolled(user: User = Depends(get_current_user)) -> User:
    """Blocks access until voice enrollment is complete (or non-voice alt set)."""
    if not user.voice_registered and not user.non_voice_method:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Voice enrollment required before accessing this resource.",
            headers={"X-Enrollment-Required": "true"},
        )
    return user


def require_roles(*roles: RoleEnum):
    """Dependency factory for role-based access control."""
    async def checker(user: User = Depends(require_enrolled)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user
    checker.__tm_roles__ = tuple(r.value for r in roles)
    return checker


require_supervisor        = require_roles(RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin)
require_meeting_manager   = require_roles(RoleEnum.sub_manager, RoleEnum.manager)
require_manager           = require_roles(RoleEnum.manager, RoleEnum.admin)
require_admin             = require_roles(RoleEnum.admin)
require_auditor           = require_roles(RoleEnum.auditor, RoleEnum.admin)
require_governance_viewer = require_roles(RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor)


def step_up_window_minutes() -> int:
    return int(_auth_cfg().get("step_up_window_minutes", 10))


def has_fresh_step_up(request: Request) -> bool:
    payload = getattr(request.state, "token_payload", None) or {}
    sut = payload.get("sut")
    if not sut:
        return False
    return (utcnow().timestamp() - float(sut)) <= step_up_window_minutes() * 60


def require_step_up(*roles: RoleEnum):
    """
    Supports fresh step-up verification when `auth.step_up_enforced` is enabled;
    by default allows Copy_app Bearer sessions smoothly while exposing /auth/step-up.
    """
    base = require_roles(*roles) if roles else get_current_user

    async def checker(request: Request, user: User = Depends(base)) -> User:
        if bool(_auth_cfg().get("step_up_enforced", False)) and not has_fresh_step_up(request):
            raise HTTPException(
                status_code=401,
                detail="Re-verify with your TOTP code or PIN to continue.",
                headers={"X-TM-Step-Up": "required", "WWW-Authenticate": "Bearer"},
            )
        return user
    checker.__tm_roles__ = tuple(r.value for r in roles) if roles else ("*",)
    checker.__tm_step_up__ = True
    return checker


def visible_users_for_actor(actor: User, users: list[User]) -> list[User]:
    """Department isolation: sub_manager only accesses their own department."""
    from app.core.security.scope import filter_users
    if actor.role == RoleEnum.sub_manager:
        return filter_users(actor, users)
    return users


def release_deleted_user_identifiers(user: User) -> tuple[str, str]:
    """Archive a deactivated user's username/email so new or edited accounts can reuse them."""
    orig_username = user.username
    orig_email = user.email
    short_id = (user.id or "")[:8] or secrets.token_hex(4)
    if not orig_username.startswith("deleted_"):
        user.username = f"deleted_{short_id}_{orig_username}"[:64]
    if not orig_email.lower().startswith("deleted+"):
        user.email = f"deleted+{short_id}.{orig_email}"[:255]
    return orig_username, orig_email


async def ensure_unique_user_identity(
    db: AsyncSession,
    *,
    username: str | None = None,
    email: str | None = None,
    exclude_user_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Ensure username/email do not collide with active users, freeing any legacy inactive holders."""
    released = False
    clean_un = username.strip().lower() if username is not None else None
    clean_em = email.strip().lower() if email is not None else None

    if clean_un is not None:
        q = select(User).where(func.lower(User.username) == clean_un)
        if exclude_user_id:
            q = q.where(User.id != exclude_user_id)
        for existing in (await db.execute(q)).scalars().all():
            if existing.is_active:
                raise HTTPException(status_code=409, detail="Username already taken")
            release_deleted_user_identifiers(existing)
            released = True

    if clean_em is not None:
        q = select(User).where(func.lower(User.email) == clean_em)
        if exclude_user_id:
            q = q.where(User.id != exclude_user_id)
        for existing in (await db.execute(q)).scalars().all():
            if existing.is_active:
                raise HTTPException(status_code=409, detail="Email already registered")
            release_deleted_user_identifiers(existing)
            released = True

    if released:
        await db.flush()
    return clean_un, clean_em
