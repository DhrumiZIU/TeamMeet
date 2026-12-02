"""
app/core/security/replay.py
Audio replay detection via acoustic energy/spectral trajectory fingerprinting.
Prevents attackers from submitting previously recorded voice clips again.
"""
import hashlib
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security.auth import ensure_utc, utcnow
from app.db.models import AudioFingerprint, SpoofEvent


@dataclass
class ReplayCheckResult:
    is_replay: bool
    fingerprint: str
    prior_user_id: Optional[str] = None


def compute_audio_fingerprint(audio: np.ndarray, sr: int = 16000) -> str:
    """
    Compute a deterministic 64-char SHA-256 fingerprint of quantized amplitude-normalized
    time-frequency frame envelopes so exact/near-duplicate replays match reliably.
    """
    if len(audio) == 0:
        return hashlib.sha256(b"empty").hexdigest()

    arr = audio.astype(np.float32)
    arr = arr - float(np.mean(arr))
    rms = float(np.sqrt(np.mean(arr ** 2))) + 1e-8
    norm = arr / rms

    # Split into 32 uniform temporal buckets -> 3-bit quantized log-RMS + ZCR signature
    n_buckets = 32
    bucket_len = max(1, len(norm) // n_buckets)
    feats: list[int] = []
    for i in range(n_buckets):
        seg = norm[i * bucket_len: (i + 1) * bucket_len]
        if len(seg) < 4:
            feats.extend([0, 0])
            continue
        b_rms = float(np.sqrt(np.mean(seg ** 2)))
        q_rms = int(np.clip(round(b_rms * 8.0), 0, 31))
        zcr = float(np.mean(np.abs(np.diff(np.signbit(seg)))))
        q_zcr = int(np.clip(round(zcr * 32.0), 0, 31))
        feats.extend([q_rms, q_zcr])

    raw_bytes = bytes(feats) + f":{round(len(norm) / float(sr), 1)}".encode("utf-8")
    return hashlib.sha256(raw_bytes).hexdigest()


async def check_and_register_replay(
    db: AsyncSession,
    audio: np.ndarray,
    user_id: Optional[str] = None,
    sr: int = 16000,
    register: bool = True,
) -> ReplayCheckResult:
    """
    Check if this acoustic fingerprint was already seen within replay_fingerprint_days.
    If seen -> records SpoofEvent(spoof_type='replay') and returns is_replay=True.
    Otherwise stores the fingerprint for future replay checks.
    """
    fp = compute_audio_fingerprint(audio, sr=sr)
    now = utcnow()

    # Clean expired fingerprints opportunistically
    await db.execute(delete(AudioFingerprint).where(AudioFingerprint.expires_at < now))

    existing = (
        await db.execute(select(AudioFingerprint).where(AudioFingerprint.fingerprint == fp))
    ).scalar_one_or_none()

    if existing and ensure_utc(existing.expires_at) >= now:
        db.add(
            SpoofEvent(
                user_id=user_id,
                spoof_type="replay",
                spoof_score=1.0,
                audio_fingerprint=fp,
                details="Duplicate acoustic trajectory replay detected.",
            )
        )
        return ReplayCheckResult(is_replay=True, fingerprint=fp, prior_user_id=existing.user_id)

    if register:
        days = int(get_config()["liveness"].get("replay_fingerprint_days", 90))
        db.add(
            AudioFingerprint(
                fingerprint=fp,
                user_id=user_id,
                expires_at=now + timedelta(days=days),
            )
        )
    return ReplayCheckResult(is_replay=False, fingerprint=fp)
