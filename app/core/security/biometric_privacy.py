"""
app/core/security/biometric_privacy.py
Biometric response minimisation (SECURITY item 6).

Non-admin clients only ever learn the DECISION (accept / reject / step-up /
unknown) and coarse context — never raw similarity scores, margins, AS-Norm
z-scores or per-candidate scores, which would let an attacker probe the
matcher (hill-climbing a synthetic voice). Admins keep full diagnostics for
calibration. confidence_pct is quantised to 10-point bands for non-admins.
"""
from __future__ import annotations

from typing import Any

from app.db.models import RoleEnum

SCORE_KEYS = {
    "raw_score", "final_score", "score", "scores", "margin", "centroid_score", "sample_score", "best_sample_score",
    "second_best", "second_best_score", "z_score", "asnorm_score", "asnorm_z", "similarity", "similarities",
    "sample_consensus", "split_consistency", "probe_split_consistency", "candidate_scores", "top_scores",
    "threshold", "step_up_threshold", "raw_floor", "spoof_score",
}


def is_privileged(user) -> bool:
    return getattr(user, "role", None) == RoleEnum.admin


def _quantise(v: Any) -> Any:
    try:
        return int(round(float(v) / 10.0) * 10)
    except (TypeError, ValueError):
        return v


def minimise(payload: Any, user=None) -> Any:
    """Recursively strip score fields unless the caller is an admin."""
    if user is not None and is_privileged(user):
        return payload
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            if k in SCORE_KEYS:
                continue
            if k in ("confidence_pct", "speaker_confidence"):
                out[k] = _quantise(v)
                continue
            out[k] = minimise(v, None)
        return out
    if isinstance(payload, list):
        return [minimise(v, None) for v in payload]
    return payload


# ── Central enforcement: rate-limit + minimise every biometric endpoint ─────────
import hashlib  # noqa: E402
import json  # noqa: E402

from fastapi import Request  # noqa: E402
from fastapi.responses import JSONResponse, Response  # noqa: E402

BIOMETRIC_PREFIXES = ("/identify", "/verify", "/challenge", "/attendance/checkin", "/attendance/checkout",
                      "/voice/", "/live/diarize-meeting", "/live/check-wake", "/enroll/sample", "/me/re-record",
                      "/me/add-samples", "/analytics/ask-ai-voice")
PROBE_LIMITED = {"/identify": "biometric", "/verify": "biometric", "/challenge": "challenge",
                 "/attendance/checkin": "biometric", "/attendance/checkout": "biometric"}


def _subject(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    ip = request.client.host if request.client else "unknown"
    return ip + ":" + hashlib.sha256(auth.encode()).hexdigest()[:16]


async def biometric_middleware(request: Request, call_next):
    path = request.url.path
    if not path.startswith(BIOMETRIC_PREFIXES):
        return await call_next(request)
    limit_name = PROBE_LIMITED.get(path)
    if limit_name and request.method == "POST":
        from app.core.security import ratelimit
        ok, retry = ratelimit.hit(f"{limit_name}:{_subject(request)}",
                                  *ratelimit._limit_for(limit_name, ratelimit.DEFAULTS[limit_name]))
        if not ok:
            return JSONResponse(status_code=429, content={"detail": "Too many biometric attempts. Please wait."},
                                headers={"Retry-After": str(int(retry) + 1)})
    response = await call_next(request)
    role = request.scope.get("state", {}).get("user_role")
    if role == RoleEnum.admin or "application/json" not in response.headers.get("content-type", ""):
        return response
    body = b""
    async for chunk in response.body_iterator:
        body += chunk
    try:
        data = minimise(json.loads(body or b"null"), None)
        new_body = json.dumps(data).encode()
    except ValueError:
        new_body = body
    headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length",)}
    return Response(content=new_body, status_code=response.status_code, headers=headers,
                    media_type="application/json")
