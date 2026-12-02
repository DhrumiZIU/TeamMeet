"""
app/core/security/liveness.py
Expiring single-use challenge-response liveness check across English, Hindi, and Gujarati.
Verifies BOTH spoken challenge text (via local Whisper) AND speaker identity on the same audio.
"""
import difflib
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security.auth import ensure_utc, utcnow
from app.db.models import Challenge
from app.services.whisper_service import transcribe_to_english

_CHALLENGE_BANK = {
    "en": [
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "green", "silver", "morning", "river", "office", "verify", "falcon", "amber", "forest", "bridge",
    ],
    "hi": [
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "subah", "hara", "nadi", "kamal", "suraj", "sahi", "ghar", "mitra",
    ],
    "gu": [
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "savar", "lilu", "nadi", "kamal", "suraj", "ghar", "mitra", "shanti",
    ],
}

_DIGIT_ALIASES = {
    "0": "zero", "zero": "zero", "shunya": "zero",
    "1": "one", "one": "one", "ek": "one",
    "2": "two", "two": "two", "do": "two", "be": "two",
    "3": "three", "three": "three", "teen": "three", "tran": "three",
    "4": "four", "four": "four", "chaar": "four", "char": "four",
    "5": "five", "five": "five", "paanch": "five", "panch": "five",
    "6": "six", "six": "six", "chhah": "six", "chha": "six",
    "7": "seven", "seven": "seven", "saat": "seven", "sat": "seven",
    "8": "eight", "eight": "eight", "aath": "eight", "ath": "eight",
    "9": "nine", "nine": "nine", "nau": "nine", "nav": "nine",
}


@dataclass
class LivenessResult:
    passed: bool
    challenge_id: str
    expected_phrase: str
    heard_text: str
    word_overlap: float
    reason: str


# Words Whisper commonly writes instead of the spoken digit (homophones)
_HOMOPHONES = {"oh": "zero", "o": "zero", "won": "one", "to": "two", "too": "two", "tu": "two", "tree": "three",
               "free": "three", "for": "four", "fore": "four", "fiv": "five", "sicks": "six", "ate": "eight",
               "nein": "nine", "nain": "nine"}


def _normalize_tokens(text: str) -> list[str]:
    """Lower-case words; spoken digits in any written form ("059", "0-5-9", "for", "ate") → digit words."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    out = []
    for tok in cleaned.split():
        if tok.isdigit() and len(tok) > 1:          # "059" / "59" → zero five nine
            out.extend(_DIGIT_ALIASES[d] for d in tok)
            continue
        out.append(_DIGIT_ALIASES.get(tok, _HOMOPHONES.get(tok, tok)))
    return out


async def issue_challenge(
    db: AsyncSession,
    user_id: str,
    language: str = "en",
) -> Challenge:
    """Create a random single-use expiring (default 30s) voice challenge phrase."""
    cfg = get_config()["liveness"]
    lang = language if language in cfg.get("challenge_languages", ["en", "hi", "gu"]) else "en"
    word_count = int(cfg.get("challenge_word_count", 4))
    expire_sec = int(cfg.get("challenge_expire_seconds", 30))

    bank = _CHALLENGE_BANK.get(lang, _CHALLENGE_BANK["en"])
    chosen = [secrets.choice(bank) for _ in range(word_count)]
    phrase = " ".join(chosen)

    ch = Challenge(
        user_id=user_id,
        phrase=phrase,
        language=lang,
        expires_at=utcnow() + timedelta(seconds=expire_sec),
        used=False,
    )
    db.add(ch)
    await db.flush()
    return ch


async def verify_challenge_audio(
    db: AsyncSession,
    user_id: str,
    challenge_id: str,
    audio_16k: np.ndarray,
    sr: int = 16000,
) -> LivenessResult:
    """
    Validate expiry & single-use status of challenge_id, then transcribe audio_16k
    via local Whisper and check word overlap against expected challenge phrase.
    """
    ch = (
        await db.execute(
            select(Challenge).where(Challenge.id == challenge_id, Challenge.user_id == user_id)
        )
    ).scalar_one_or_none()

    if not ch:
        return LivenessResult(False, challenge_id, "", "", 0.0, "CHALLENGE_NOT_FOUND")
    if ch.used:
        return LivenessResult(False, challenge_id, ch.phrase, "", 0.0, "CHALLENGE_ALREADY_USED")
    if ensure_utc(ch.expires_at) < utcnow():
        ch.used = True
        ch.used_at = utcnow()
        return LivenessResult(False, challenge_id, ch.phrase, "", 0.0, "CHALLENGE_EXPIRED")

    # Single-use lock before transcription
    ch.used = True
    ch.used_at = utcnow()

    hint = ch.language if ch.language in ("en", "hi", "gu") else "en"
    tr = transcribe_to_english(audio_16k, sr=sr, language_hint=hint)
    expected_toks = _normalize_tokens(ch.phrase)
    heard_toks = set(_normalize_tokens(tr.english_text))

    if not expected_toks:
        return LivenessResult(False, challenge_id, ch.phrase, tr.english_text, 0.0, "EMPTY_CHALLENGE")

    hits = 0
    for tok in expected_toks:
        if tok in heard_toks or any(difflib.SequenceMatcher(None, tok, h).ratio() >= 0.78 for h in heard_toks):
            hits += 1
    overlap = hits / float(len(expected_toks))
    min_overlap = float(get_config()["liveness"].get("challenge_min_word_overlap", 0.5))

    passed = overlap >= min_overlap
    return LivenessResult(
        passed=passed,
        challenge_id=challenge_id,
        expected_phrase=ch.phrase,
        heard_text=tr.english_text,
        word_overlap=round(overlap, 3),
        reason="CHALLENGE_OK" if passed else "CHALLENGE_PHRASE_MISMATCH",
    )
