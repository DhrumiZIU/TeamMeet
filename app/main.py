"""
app/main.py
FastAPI application entry point.
Registers routers, middleware, rate limiting, CORS, startup hooks, and Phase 2-5 domains.
"""
import asyncio
import importlib
import json
import logging
import os
import sys
from contextlib import asynccontextmanager

if os.name == "nt":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api import (
    analytics,
    attendance,
    audit,
    auth,
    challenge,
    enroll,
    health,
    identify,
    integrations,
    live,
    notifications,
    privacy,
    settings,
    tasks,
    users,
)
from app.config.settings import get_config, get_strings
from app.core.security.auth import hash_password
from app.core.security.biometric_privacy import biometric_middleware
from app.db.models import RoleEnum, User
from app.db.session import AsyncSessionLocal, init_db
from app.services.notifications import standup_scheduler_loop
from app.services.scheduled_jobs import security_jobs_loop

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("voicemanager")

_CFG = get_config()


# ── Lifespan (startup / shutdown) ─────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("TaskMeet starting up…")
    os.makedirs("data/temp", exist_ok=True)
    os.makedirs("data/backups", exist_ok=True)
    os.makedirs("logs", exist_ok=True)
    for d in ("data/temp", "data/backups", "logs"):
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    await init_db()
    await _seed_admin()
    logger.info("Database ready.")
    sched_task = asyncio.create_task(standup_scheduler_loop(AsyncSessionLocal))
    sec_task = asyncio.create_task(security_jobs_loop(AsyncSessionLocal))
    warm_task = None
    if not os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("VM_SKIP_MODEL_WARMUP"):
        def _warm_audio_models():
            try:
                from app.core.audio.vad import get_vad_model
                from app.core.embedding.model_loader import get_ecapa_model
                get_vad_model()
                get_ecapa_model()
                logger.info("Live speaker ID models pre-warmed (Silero VAD + ECAPA-TDNN).")
            except Exception as _exc:
                logger.warning(f"Audio model warmup skipped: {_exc}")
        warm_task = asyncio.create_task(asyncio.to_thread(_warm_audio_models))
    try:
        yield
    finally:
        for t in (sched_task, sec_task, warm_task):
            if t is None:
                continue
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        logger.info("TaskMeet shutting down.")


async def _seed_admin():
    """Create a default admin user on first run if none exists."""
    admin_username = os.environ.get("VM_ADMIN_USERNAME", "admin")
    admin_password = os.environ.get("VM_ADMIN_PASSWORD", "Admin@1234!")
    admin_email    = os.environ.get("VM_ADMIN_EMAIL",    "admin@company.com")

    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        result = await db.execute(
            select(User.id).where(User.role == RoleEnum.admin).limit(1)
        )
        if result.scalar_one_or_none() is None:
            admin = User(
                username=admin_username,
                email=admin_email,
                full_name="System Administrator",
                hashed_password=hash_password(admin_password),
                role=RoleEnum.admin,
                voice_registered=True,  # admin bypasses voice enrollment
                enrollment_step=6,
            )
            db.add(admin)
            await db.commit()
            logger.info(
                f"Default admin created: username='{admin_username}' "
                "– CHANGE THE PASSWORD IMMEDIATELY via /auth/me"
            )


# ── Rate limiter ──────────────────────────────────────────────────────────────

limiter = Limiter(key_func=get_remote_address)


# ── App ───────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="TaskMeet",
    description="AI Team Manager — 7 PM Voice Stand-Up, Speaker Recognition & Executive Tracking.",
    version=str(_CFG["app"].get("version", "2.0.0")),
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS – restrict to configured origins
origins = _CFG["app"].get("cors_origins", ["http://localhost:5173"])
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-TM-Step-Up", "X-TM-Action-Required", "X-TM-MFA", "Retry-After", "Content-Disposition",
                    "X-Enrollment-Required"],
)

# Biometric anti-probing: rate limits + score minimisation for non-admin callers
app.middleware("http")(biometric_middleware)

# TrustedHost – blocks DNS-rebinding / Host-header attacks.
_net = _CFG.get("network", {})
_allowed_hosts = list(_net.get("allowed_hosts", ["127.0.0.1", "localhost", "::1", "[::1]", "test", "testserver"]))
if os.environ.get("VM_LAN_HOST"):
    _allowed_hosts.append(os.environ["VM_LAN_HOST"])
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts)


# ── Security headers middleware ───────────────────────────────────────────────

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    req_path = request.url.path or ""
    if req_path == "/" or req_path.endswith(".html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"]    = "nosniff"
    response.headers["X-Frame-Options"]           = "DENY"
    response.headers["X-XSS-Protection"]          = "1; mode=block"
    response.headers["Referrer-Policy"]           = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"]   = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self' http://127.0.0.1:8000 http://localhost:8000 ws://127.0.0.1:8000 ws://localhost:8000; "
        "media-src 'self' blob:; "
        "img-src 'self' data: blob:;"
    )
    return response


# ── Localized Strings Endpoint ────────────────────────────────────────────────

@app.get("/config/strings/{lang}.json")
async def get_localized_strings(lang: str):
    return get_strings(lang)


# ── Routers ───────────────────────────────────────────────────────────────────

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(enroll.router)
app.include_router(challenge.router)
app.include_router(identify.router)
app.include_router(live.router)
app.include_router(attendance.router)
app.include_router(analytics.router)
app.include_router(tasks.router)
app.include_router(users.router)
app.include_router(privacy.router)
app.include_router(audit.router)
app.include_router(settings.router)
app.include_router(integrations.router)
app.include_router(notifications.router)

# v2 domain routers (each lives in its own module; registered if present)
for _mod_name in ("security_admin", "workspace", "meetings", "mywork", "admin_ops", "voice_admin"):
    try:
        _mod = importlib.import_module(f"app.api.{_mod_name}")
    except ModuleNotFoundError as _e:
        if _e.name != f"app.api.{_mod_name}":
            raise
        continue
    app.include_router(_mod.router)

# Serve frontend static files
frontend_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.isdir(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")


# ── Global error handler ──────────────────────────────────────────────────────

@app.exception_handler(Exception)
async def generic_error_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled error: {exc}", exc_info=True)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})
