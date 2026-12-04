"""
api/index.py
TaskMeet API as a Vercel Python serverless function.

This serves the non-voice half of TaskMeet — auth, tasks, users, meetings,
workspace, mywork, settings, analytics, audit — from the same origin as the
static frontend, so the browser needs no CORS and no API base URL.

What is deliberately NOT here
-----------------------------
Voice enrollment, speaker identification and the /live WebSocket. They need
torch (635 MB installed) against a 250 MB function limit, and Vercel functions
cannot hold a WebSocket open. Those routes answer 503 with an explanation
rather than 404, so the cause is visible in the browser's network tab instead
of looking like a missing endpoint. Running them requires the container
backend (see Dockerfile / render.yaml).

Storage
-------
Vercel's filesystem is read-only except /tmp, which is per-instance and
cleared when the instance recycles. The database therefore lives in /tmp and
is recreated on each cold start, with the admin account re-seeded, so
VM_ADMIN_USERNAME / VM_ADMIN_PASSWORD always work. Data written through the
app does NOT survive a cold start. Set VM_DATABASE_URL to a Postgres URL
(Neon, Supabase, Vercel Postgres) for real persistence; nothing else needs to
change.
"""
import os

# ---------------------------------------------------------------------------
# Environment must be set BEFORE importing anything under app.*, because
# app/db/session.py reads VM_DATABASE_URL and builds the engine at import time.
# ---------------------------------------------------------------------------
_TMP_DIR = "/tmp/taskmeet"
os.makedirs(_TMP_DIR, exist_ok=True)
os.makedirs(f"{_TMP_DIR}/temp", exist_ok=True)
os.makedirs(f"{_TMP_DIR}/backups", exist_ok=True)


def _asyncpg_url(raw: str) -> str:
    """
    Turn a provider's Postgres URL into one SQLAlchemy's asyncpg driver accepts.

    Vercel/Neon/Supabase hand out libpq-style URLs such as
        postgres://user:pw@host/db?sslmode=require&channel_binding=require
    which break asyncpg two ways: the driver must be named in the scheme, and
    asyncpg rejects libpq-only query parameters like sslmode and
    channel_binding. SQLAlchemy's asyncpg dialect reads `ssl` instead.
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(raw.strip())

    scheme = parts.scheme
    if scheme in ("postgres", "postgresql"):
        scheme = "postgresql+asyncpg"

    # Keep only parameters asyncpg understands; remember whether TLS was asked
    # for, since managed Postgres always requires it.
    drop = {"sslmode", "channel_binding", "options", "sslcert", "sslkey", "sslrootcert"}
    kept, wants_ssl = [], False
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "sslmode":
            wants_ssl = value not in ("disable", "allow")
            continue
        if key in drop:
            continue
        if key == "ssl":
            wants_ssl = True
            continue
        kept.append((key, value))
    if wants_ssl or "neon.tech" in parts.netloc or "supabase" in parts.netloc:
        kept.append(("ssl", "require"))

    return urlunsplit((scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


# Prefer a real shared database when one is configured.
#
# Without it, each serverless instance keeps its own /tmp SQLite: the login
# that created a session row lands on one instance, the next request on
# another that has never seen it, so the sid check in
# app/core/security/auth.py fails and the browser is bounced to the sign-in
# page. A shared database is what makes a session survive across instances.
_pg = ""
for _var in ("VM_DATABASE_URL", "POSTGRES_URL_NON_POOLING", "POSTGRES_URL",
             "DATABASE_URL_UNPOOLED", "DATABASE_URL"):
    _val = (os.environ.get(_var) or "").strip()
    if _val and "postgres" in _val:
        _pg = _asyncpg_url(_val)
        break

STATELESS = not _pg

if _pg:
    os.environ["VM_DATABASE_URL"] = _pg
else:
    # Four slashes: scheme:/// + absolute /tmp/... path
    os.environ.setdefault(
        "VM_DATABASE_URL", f"sqlite+aiosqlite:////{_TMP_DIR.lstrip('/')}/taskmeet.db"
    )
    # No shared database, so a session cannot be looked up on the instance
    # that did not create it. Validate sessions from the signed token alone,
    # and issue long-lived access tokens because /auth/refresh needs the
    # refresh row that only the login instance has. Both are scoped to this
    # entry point; the container backend keeps full session security.
    os.environ.setdefault("VM_STATELESS_SESSIONS", "1")
    os.environ.setdefault("VM_ACCESS_TOKEN_MINUTES", "720")
os.environ.setdefault("VM_SKIP_MODEL_WARMUP", "1")   # no model loading in a function
os.environ.setdefault("HF_HOME", f"{_TMP_DIR}/hf")
# VM_SECRET_KEY and VM_ENCRYPTION_KEY are deliberately NOT defaulted: a blank
# signing key would quietly issue forgeable tokens. They must be set as Vercel
# environment variables, and the app should fail loudly if they are missing.

import importlib
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config.settings import get_strings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("taskmeet.serverless")

# ---------------------------------------------------------------------------
# Routes that cannot work in a serverless function.
# ---------------------------------------------------------------------------
# Whole routers whose every endpoint runs a model or needs a socket.
VOICE_ONLY_PREFIXES = (
    "/identify",
    "/challenge",
    "/live",
    "/voice-admin",
    "/voice/",
)

# Individual endpoints inside otherwise-usable routers that do need the model.
#
# The enrollment router is a mix: recording a sample runs Silero VAD and
# ECAPA-TDNN, but recording consent, opting out of voice and wiping an existing
# profile are ordinary database writes. Blocking the whole "/enroll" prefix
# (as this file first did) also broke "Skip Voice for Now", which is exactly
# the escape hatch a user needs when voice is unavailable.
VOICE_ONLY_PATHS = frozenset({
    "/enroll/sample",      # decode + VAD + embedding
    "/enroll/complete",    # centroid over stored embeddings
    "/me/add-samples",     # same as /enroll/sample
})

_VOICE_UNAVAILABLE = {
    "detail": (
        "Voice features are unavailable on this deployment. Speaker "
        "recognition needs PyTorch (635 MB) and the live stand-up needs a "
        "WebSocket, neither of which fits a serverless function. Deploy the "
        "container backend (Dockerfile / render.yaml) and point the frontend "
        "at it to enable them."
    ),
    "code": "voice_requires_container_backend",
}

# Routers that import without the ML stack. 'live' is excluded entirely: it
# needs sklearn and a persistent WebSocket.
#
# 'enroll' is included even though some of its endpoints need the model: it
# imports cleanly (torch is behind app/core/lazy.py), so its database-only
# endpoints serve normally while VOICE_ONLY_PATHS answers 503 for the rest.
# Without it, "Skip Voice for Now" had no route to call at all.
_ROUTER_MODULES = (
    "health", "auth", "attendance", "analytics", "tasks", "users",
    "privacy", "audit", "settings", "integrations", "notifications",
    "security_admin", "workspace", "meetings", "mywork", "admin_ops",
    "enroll",
)

app = FastAPI(
    title="TaskMeet API (serverless)",
    description="Non-voice TaskMeet API, served same-origin with the frontend.",
    docs_url="/docs",
    redoc_url="/redoc",
)


@app.middleware("http")
async def serverless_guards(request: Request, call_next):
    """Short-circuit voice routes, then add security headers."""
    path = (request.url.path or "").rstrip("/") or "/"
    if path in VOICE_ONLY_PATHS or any(
        path == p.rstrip("/") or path.startswith(p)
        for p in VOICE_ONLY_PREFIXES
    ):
        return JSONResponse(status_code=503, content=_VOICE_UNAVAILABLE)

    await _ensure_db_ready()

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-TaskMeet-Backend"] = "vercel-serverless"
    return response


# ---------------------------------------------------------------------------
# One-time initialisation per instance.
#
# Vercel's Python runtime does not reliably emit ASGI lifespan events, so the
# database is prepared on the first request instead of at startup. The flag
# makes later requests on the same warm instance skip straight through.
# ---------------------------------------------------------------------------
_db_ready = False


async def _ensure_db_ready() -> None:
    global _db_ready
    if _db_ready:
        return

    from app.db.session import init_db
    await init_db()
    await _seed_admin()
    _db_ready = True
    logger.info("serverless: database initialised and admin seeded")


async def _seed_admin() -> None:
    """
    Create the first admin if the database has none.

    Mirrors app/main.py's _seed_admin. It is reimplemented here rather than
    imported because app.main pulls in the live router, and therefore sklearn
    and torch, which this function must not depend on.
    """
    from sqlalchemy import select

    from app.core.security.auth import hash_password
    from app.db.models import RoleEnum, User
    from app.db.session import AsyncSessionLocal

    import uuid

    username = os.environ.get("VM_ADMIN_USERNAME", "admin")
    password = os.environ.get("VM_ADMIN_PASSWORD", "Admin@1234!")
    email = os.environ.get("VM_ADMIN_EMAIL", "admin@company.com")

    # User.id defaults to a fresh uuid4. Without a shared database each
    # instance would seed the admin under a different id, so the `sub` in a
    # token minted by one instance would not resolve on any other and every
    # authenticated call would 401. Deriving the id from the username makes it
    # identical on every instance.
    admin_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"taskmeet:admin:{username}"))

    async with AsyncSessionLocal() as db:
        existing = await db.execute(select(User.id).where(User.role == RoleEnum.admin).limit(1))
        if existing.scalar_one_or_none() is not None:
            return
        db.add(User(
            id=admin_id,
            username=username,
            email=email,
            full_name="System Administrator",
            hashed_password=hash_password(password),
            role=RoleEnum.admin,
            voice_registered=True,     # admin bypasses voice enrollment
            enrollment_step=6,
        ))
        await db.commit()
        logger.info("serverless: seeded admin %r", username)


# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------
_loaded, _skipped = [], []
for _name in _ROUTER_MODULES:
    try:
        _mod = importlib.import_module(f"app.api.{_name}")
    except ModuleNotFoundError as exc:
        _skipped.append((_name, f"missing module: {exc.name}"))
        continue
    except Exception as exc:                      # noqa: BLE001 - keep booting
        # A router that needs an absent dependency must not take down the
        # whole API; the rest still serves.
        _skipped.append((_name, f"{type(exc).__name__}: {exc}"))
        continue
    router = getattr(_mod, "router", None)
    if router is None:
        _skipped.append((_name, "no 'router' attribute"))
        continue
    app.include_router(router)
    _loaded.append(_name)

logger.info("serverless: routers loaded=%s skipped=%s", _loaded, _skipped)


@app.get("/config/strings/{lang}.json")
async def localized_strings(lang: str):
    return get_strings(lang)


@app.post("/api/cron/tick")
@app.get("/api/cron/tick")
async def cron_tick(request: Request, standup: int = 0):
    """
    Replacement for the always-on scheduler loops, driven by Vercel Cron.

    app/main.py runs standup_scheduler_loop and security_jobs_loop forever,
    which a serverless function cannot: it exists only for the length of a
    request. This endpoint performs one iteration of the same work, so an
    external scheduler can drive it.

    Call with ?standup=1 to also send the daily stand-up reminders; the cron
    entry in vercel.json does that at 19:00 UTC. Plain calls only drain the
    scheduled-job and security queues, which is safe to repeat as often as
    you like.

    Protected by CRON_SECRET: Vercel sends it as a bearer token on cron
    invocations. If the variable is unset the endpoint refuses to run rather
    than leaving an unauthenticated trigger exposed.
    """
    expected = (os.environ.get("CRON_SECRET") or "").strip()
    if not expected:
        return JSONResponse(status_code=503, content={
            "detail": "CRON_SECRET is not configured; refusing to run unauthenticated.",
        })

    supplied = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    # Constant-time compare: this is a shared secret on a public URL.
    import hmac
    if not hmac.compare_digest(supplied, expected):
        return JSONResponse(status_code=401, content={"detail": "Bad or missing cron secret."})

    await _ensure_db_ready()

    from app.db.session import AsyncSessionLocal
    from app.services.notifications import (
        process_scheduled_jobs,
        trigger_daily_standup_reminders,
    )
    from app.services.scheduled_jobs import run_due_jobs

    result: dict = {"scheduled_jobs": None, "standup_notified": None, "security_jobs": "ok"}

    async with AsyncSessionLocal() as db:
        result["scheduled_jobs"] = await process_scheduled_jobs(db)
        if standup:
            result["standup_notified"] = await trigger_daily_standup_reminders(db)
        await db.commit()

    try:
        await run_due_jobs(AsyncSessionLocal)
    except Exception as exc:                        # noqa: BLE001
        # A failing security job must not cost us the scheduled-job work above.
        logger.warning("cron: security jobs failed: %s", exc)
        result["security_jobs"] = f"failed: {type(exc).__name__}"

    logger.info("cron tick: %s", result)
    return result


@app.get("/api/_diag")
async def diagnostics():
    """Deployment self-check: which routers loaded and why any were skipped."""
    is_pg = "postgres" in os.environ.get("VM_DATABASE_URL", "")
    return {
        "backend": "vercel-serverless",
        "routers_loaded": _loaded,
        "routers_skipped": [{"module": m, "reason": r} for m, r in _skipped],
        "voice_available": False,
        "voice_prefixes_disabled": list(VOICE_ONLY_PREFIXES),
        "voice_paths_disabled": sorted(VOICE_ONLY_PATHS),
        "database": "postgres (shared)" if is_pg else "sqlite in /tmp (per-instance)",
        "sessions_survive_across_instances": True,
        "session_validation": "shared-db" if is_pg else "stateless (signed token only)",
        "access_token_minutes": int(os.environ.get("VM_ACCESS_TOKEN_MINUTES", "15")),
        "warning": None if is_pg else (
            "No shared database: each serverless instance keeps its own /tmp "
            "SQLite. Sessions work regardless, because they are validated "
            "from the signed token rather than a database row, but data "
            "written through the app lives only on the instance that handled "
            "the request and disappears when that instance recycles. Session "
            "revocation is also unavailable until an access token expires. "
            "Link a Postgres database (VM_DATABASE_URL, POSTGRES_URL or "
            "DATABASE_URL) for durable, shared storage."
        ),
        "db_initialised": _db_ready,
    }


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    logger.error("unhandled error on %s: %s", request.url.path, exc, exc_info=True)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})
