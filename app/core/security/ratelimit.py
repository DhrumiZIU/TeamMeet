"""
app/core/security/ratelimit.py
Small in-process sliding-window rate limiter (local-first, no Redis).
"""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional

from fastapi import HTTPException, Request

from app.config.settings import get_config

_lock = threading.Lock()
_hits: Dict[str, Deque[float]] = defaultdict(deque)
_MAX_KEYS = 50_000


def _prune_if_needed() -> None:
    if len(_hits) > _MAX_KEYS:
        now = time.monotonic()
        for k in [k for k, q in _hits.items() if not q or now - q[-1] > 3600][: _MAX_KEYS // 2]:
            _hits.pop(k, None)


def hit(key: str, limit: int, window_seconds: float) -> tuple[bool, float]:
    """Record one hit. Returns (allowed, retry_after_seconds)."""
    now = time.monotonic()
    with _lock:
        q = _hits[key]
        while q and now - q[0] > window_seconds:
            q.popleft()
        if len(q) >= limit:
            return False, max(0.0, window_seconds - (now - q[0]))
        q.append(now)
        _prune_if_needed()
        return True, 0.0


def reset(prefix: str = "") -> None:
    with _lock:
        for k in [k for k in _hits if k.startswith(prefix)]:
            _hits.pop(k, None)


def client_ip(request: Optional[Request]) -> str:
    if request is None or request.client is None:
        return "unknown"
    return request.client.host or "unknown"


def _limit_for(name: str, default: str) -> tuple[int, float]:
    spec = (get_config().get("rate_limits", {}) or {}).get(name, default)
    count, _, per = str(spec).partition("/")
    window = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}.get(per.strip() or "minute", 60)
    try:
        mult = max(1.0, float(os.environ.get("VM_RATE_LIMIT_MULTIPLIER", "1")))
    except ValueError:
        mult = 1.0
    return int(int(count) * mult), float(window)


DEFAULTS = {
    "login_ip": "120/minute",
    "login_user": "10/minute",
    "step_up": "10/minute",
    "biometric": "30/minute",
    "challenge": "20/minute",
    "ws_ticket": "30/minute",
    "export": "30/minute",
    "privacy": "10/minute",
    "ws_report": "60/minute",
    "ws_upload": "30/minute",
    "meeting_transcribe": "10/minute",
    "voice_quality_check": "30/minute",
    "voice_calibration": "4/hour",
}


def enforce(request: Request, name: str, subject: Optional[str] = None) -> None:
    """Raise 429 when the named limit is exceeded for (subject or client IP)."""
    limit, window = _limit_for(name, DEFAULTS.get(name, "60/minute"))
    key = f"{name}:{subject or client_ip(request)}"
    ok, retry = hit(key, limit, window)
    if not ok:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please slow down and try again shortly.",
            headers={"Retry-After": str(int(retry) + 1)},
        )
