"""
app/services/tts_service.py — local, free neural text-to-speech for the AI meeting host.

Everything here is free for commercial use and runs on CPU; nothing is a paid API and nothing
leaves the machine. Providers are tried in order and the first one installed wins, so the app
works with none of them installed (the browser's own speechSynthesis stays the final fallback).

    kokoro   Kokoro-82M (Apache-2.0)  — English, 82 M params, the best quality/CPU trade-off here
    piper    Piper (MIT)              — ~40 languages incl. Hindi & Gujarati, fastest on CPU
    espeak   eSpeak NG (GPL)          — robotic, but tiny and nearly always present on Linux

Install whichever you want; none is a hard dependency:

    pip install kokoro>=0.9 soundfile      # English, needs `espeak-ng` on the system too
    pip install piper-tts                  # multilingual, then download a .onnx voice
                                           # https://huggingface.co/rhasspy/piper-voices

Config (config/config.json → "tts"):
    {"enabled": true, "provider": "auto", "voice": "af_heart", "speed": 1.0,
     "piper_voices": {"hi": "data/models/piper/hi_IN-pratham-medium.onnx"}}

Model choice, and why
─────────────────────
Kokoro-82M is the recommendation for this app: Apache-2.0 (so commercial use is fine), 82 M
parameters, and it synthesises faster than real time on a laptop CPU. The larger/expressive models
— VoxCPM2, Qwen3-TTS, Step Audio EditX, CosyVoice, Chatterbox, F5-TTS, Fish Audio S2 — want a GPU,
and the cloning-focused ones (Fish Audio S2-Pro, F5-TTS) are not licensed for commercial use. For
Hindi and Gujarati, Piper's per-language voices are the practical CPU option.

NOTE: none of this affects speech RECOGNITION accuracy. TTS is how the app SPEAKS; accuracy of
voice → text and task assignment comes from whisper_service.py.
"""
from __future__ import annotations

import io
import logging
import os
import threading
import wave
from dataclasses import dataclass
from typing import List, Optional

import numpy as np

from app.config.settings import get_config, resolve_path

logger = logging.getLogger("taskmeet.tts")

PROVIDERS = ("kokoro", "piper", "espeak")
_LOCK = threading.Lock()
_ENGINES: dict = {}
_FAILURES: dict = {}


@dataclass
class Speech:
    wav_bytes: bytes
    sample_rate: int
    provider: str
    voice: str


def _cfg() -> dict:
    return get_config().get("tts", {}) or {}


def tts_enabled() -> bool:
    return bool(_cfg().get("enabled", True))


def _pcm_to_wav(samples: np.ndarray, sr: int) -> bytes:
    """float32 [-1, 1] → 16-bit mono WAV bytes."""
    x = np.asarray(samples, dtype=np.float32).flatten()
    if x.size:
        peak = float(np.max(np.abs(x)))
        if peak > 1.0:
            x = x / peak
    pcm16 = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(pcm16.tobytes())
    return buf.getvalue()


# ── Kokoro-82M (Apache-2.0, English) ─────────────────────────────────────────
def _kokoro_voice(requested: Optional[str]) -> str:
    return requested or str(_cfg().get("voice") or "af_heart")


def _synth_kokoro(text: str, language: str, voice: Optional[str], speed: float) -> Speech:
    if language not in ("en", None, ""):
        raise RuntimeError("kokoro is English-only here; use piper for Hindi/Gujarati")
    engine = _ENGINES.get("kokoro")
    if engine is None:
        with _LOCK:
            engine = _ENGINES.get("kokoro")
            if engine is None:
                from kokoro import KPipeline  # type: ignore
                engine = KPipeline(lang_code="a")  # 'a' = American English
                _ENGINES["kokoro"] = engine
    v = _kokoro_voice(voice)
    chunks: List[np.ndarray] = []
    for item in engine(text, voice=v, speed=float(speed)):
        audio = item[2] if isinstance(item, (tuple, list)) and len(item) >= 3 else getattr(item, "audio", None)
        if audio is None:
            continue
        chunks.append(np.asarray(audio, dtype=np.float32).flatten())
    if not chunks:
        raise RuntimeError("kokoro produced no audio")
    return Speech(_pcm_to_wav(np.concatenate(chunks), 24000), 24000, "kokoro", v)


# ── Piper (MIT, ~40 languages incl. Hindi & Gujarati) ────────────────────────
def _piper_voice_path(language: str) -> Optional[str]:
    """Resolve a Piper .onnx voice for `language` from config, falling back to the English voice."""
    voices = _cfg().get("piper_voices", {}) or {}
    for key in (language, "en", "default"):
        p = voices.get(key)
        if p:
            full = resolve_path(p)
            if os.path.isfile(full):
                return full
    return None


def _synth_piper(text: str, language: str, voice: Optional[str], speed: float) -> Speech:
    path = resolve_path(voice) if (voice and voice.endswith(".onnx")) else _piper_voice_path(language)
    if not path or not os.path.isfile(path):
        raise RuntimeError(
            f"no piper voice for '{language}' — download one from "
            "https://huggingface.co/rhasspy/piper-voices and set tts.piper_voices"
        )
    engine = _ENGINES.get(f"piper:{path}")
    if engine is None:
        with _LOCK:
            engine = _ENGINES.get(f"piper:{path}")
            if engine is None:
                from piper.voice import PiperVoice  # type: ignore
                engine = PiperVoice.load(path)
                _ENGINES[f"piper:{path}"] = engine
    sr = int(getattr(getattr(engine, "config", None), "sample_rate", 22050) or 22050)
    chunks: List[np.ndarray] = []
    length_scale = 1.0 / max(0.25, float(speed))
    try:
        stream = engine.synthesize(text, length_scale=length_scale)
    except TypeError:  # older piper-tts signature
        stream = engine.synthesize(text)
    for chunk in stream:
        raw = getattr(chunk, "audio_int16_bytes", None)
        if raw is not None:
            chunks.append(np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0)
            sr = int(getattr(chunk, "sample_rate", sr) or sr)
            continue
        arr = getattr(chunk, "audio_float_array", None)
        if arr is not None:
            chunks.append(np.asarray(arr, dtype=np.float32).flatten())
        elif isinstance(chunk, (bytes, bytearray)):
            chunks.append(np.frombuffer(bytes(chunk), dtype="<i2").astype(np.float32) / 32768.0)
    if not chunks:
        raise RuntimeError("piper produced no audio")
    return Speech(_pcm_to_wav(np.concatenate(chunks), sr), sr, "piper", os.path.basename(path))


# ── eSpeak NG (GPL, last-resort local voice) ─────────────────────────────────
_ESPEAK_LANG = {"en": "en-us", "hi": "hi", "gu": "gu"}


def _synth_espeak(text: str, language: str, voice: Optional[str], speed: float) -> Speech:
    import shutil
    import subprocess
    exe = shutil.which("espeak-ng") or shutil.which("espeak")
    if not exe:
        raise RuntimeError("espeak-ng is not installed")
    wpm = str(int(max(80, min(260, 165 * float(speed)))))
    out = subprocess.run(
        [exe, "-v", voice or _ESPEAK_LANG.get(language, "en-us"), "-s", wpm, "--stdout", text],
        capture_output=True, timeout=30, check=True,
    ).stdout
    if not out:
        raise RuntimeError("espeak produced no audio")
    return Speech(out, 22050, "espeak", voice or _ESPEAK_LANG.get(language, "en-us"))


_SYNTH = {"kokoro": _synth_kokoro, "piper": _synth_piper, "espeak": _synth_espeak}


def provider_order(language: str) -> List[str]:
    """Which providers to try, in order. Hindi/Gujarati skip Kokoro (English-only)."""
    configured = str(_cfg().get("provider") or "auto").lower()
    if configured in PROVIDERS:
        order = [configured] + [p for p in PROVIDERS if p != configured]
    else:
        order = list(PROVIDERS)
    if language in ("hi", "gu"):
        order = [p for p in order if p != "kokoro"]
    return order


def synthesize(
    text: str,
    language: str = "en",
    voice: Optional[str] = None,
    speed: Optional[float] = None,
) -> Optional[Speech]:
    """Speak `text` with the first available local provider, or None if none can (caller then
    falls back to the browser's speechSynthesis, which always works)."""
    text = (text or "").strip()
    if not text or not tts_enabled():
        return None
    text = text[: int(_cfg().get("max_chars", 1200))]
    spd = float(_cfg().get("speed", 1.0) if speed is None else speed)
    lang = (language or "en").lower()
    for name in provider_order(lang):
        try:
            speech = _SYNTH[name](text, lang, voice, spd)
            _FAILURES.pop(name, None)
            return speech
        except Exception as exc:
            msg = str(exc)[:200]
            if _FAILURES.get(name) != msg:
                logger.info("TTS provider '%s' unavailable: %s", name, msg)
            _FAILURES[name] = msg
    return None


def tts_status() -> dict:
    """Which local voices are usable — shown on the Operations page."""
    available = {}
    for name in PROVIDERS:
        try:
            if name == "kokoro":
                import importlib.util
                ok = importlib.util.find_spec("kokoro") is not None
            elif name == "piper":
                import importlib.util
                ok = importlib.util.find_spec("piper") is not None and bool(_piper_voice_path("en"))
            else:
                import shutil
                ok = bool(shutil.which("espeak-ng") or shutil.which("espeak"))
        except Exception:
            ok = False
        available[name] = {"installed": bool(ok), "loaded": any(k.startswith(name) for k in _ENGINES),
                           "last_error": _FAILURES.get(name)}
    return {
        "enabled": tts_enabled(),
        "configured_provider": str(_cfg().get("provider") or "auto"),
        "voice": _cfg().get("voice") or "af_heart",
        "providers": available,
        "browser_fallback": True,
    }
