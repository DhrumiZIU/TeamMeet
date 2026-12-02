"""app/api/health.py – GET /health"""
import platform
import sys
from datetime import datetime, timezone

from fastapi import APIRouter

from app.config.settings import get_config
from app.core.audio.decode import find_ffmpeg
from app.core.embedding.model_loader import get_model_health

router = APIRouter(tags=["health"])

START_TIME = datetime.now(timezone.utc)


@router.get("/health")
async def health():
    ffmpeg_ok = True
    try:
        find_ffmpeg()
    except Exception:
        ffmpeg_ok = False
    cfg_app = get_config().get("app", {})
    return {
        "status": "ok",
        "version": str(cfg_app.get("version", "2.0.0")),
        "phase": int(cfg_app.get("phase", 5)),
        "python": sys.version,
        "platform": platform.platform(),
        "ffmpeg_available": ffmpeg_ok,
        "models": get_model_health(),
        "uptime_seconds": round((datetime.now(timezone.utc) - START_TIME).total_seconds(), 2),
    }
