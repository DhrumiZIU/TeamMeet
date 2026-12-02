"""
Enrollment quality coach (backend half): SNR, clipping ratio, speech seconds, bandwidth (+ loudness and a
0–100 score) for one uploaded sample, with plain-language tips. The audio is decoded in memory via the
existing decoder (its temp files are securely deleted) and is NEVER persisted; nothing biometric is
computed (no embeddings, no similarity scores).
"""
from __future__ import annotations

from typing import List

import numpy as np

from app.config.settings import get_config
from app.core.audio.decode import decode_audio_bytes
from app.core.audio.quality import evaluate_quality
from app.core.audio.vad import detect_speech


def _tips(q, rms_db: float, peak_dbfs: float, min_sec: float) -> List[str]:
    tips: List[str] = []
    codes = set(q.reason_codes)
    if "SILENCE_ONLY" in codes:
        return ["We could not hear anything. Check that the right microphone is selected, unmuted and allowed in the browser."]
    if "CLIPPING" in codes or peak_dbfs > -0.5:
        tips.append("Too loud — the signal is clipping. Move back about a hand's width or lower the input gain.")
    if "LOW_SNR" in codes:
        tips.append("Background noise is high. Close the door/window, switch off fans or AC, or move to a quieter room.")
    if "NARROW_BANDWIDTH" in codes:
        tips.append("This sounds like a phone or Bluetooth headset mic. Use the laptop's built-in or a USB microphone.")
    if "TOO_SHORT_SPEECH" in codes:
        tips.append(f"Speak for at least {min_sec:.0f} seconds — read the whole sentence at a natural pace.")
    if "SUSPICIOUS_ARTIFACTS" in codes:
        tips.append("The audio sounds synthetic or heavily compressed. Please speak live into the microphone.")
    if rms_db < -38 and "SILENCE_ONLY" not in codes:
        tips.append("Very quiet — move a little closer to the microphone or raise its level.")
    if not tips:
        tips.append("Great sample — clear, loud enough and long enough. Keep the same position for the next one.")
    return tips


def analyze_sample(data: bytes, filename: str) -> dict:
    cfg = get_config()
    max_sec = float(cfg.get("voice_lab", {}).get("quality_max_seconds", 60))
    min_sec = float(cfg.get("enrollment", {}).get("min_speech_seconds", 5.0))
    pcm, sr = decode_audio_bytes(data, filename=filename, target_sr=16000)
    total = len(pcm) / float(sr) if sr else 0.0
    if total > max_sec:
        raise ValueError(f"Sample is longer than {max_sec:.0f} seconds.")
    if total < 0.3:
        raise ValueError("Sample is too short to analyse.")
    vad = detect_speech(pcm, sr=sr)
    q = evaluate_quality(pcm, vad.speech_audio, vad.mask, sr=sr)
    peak = float(np.max(np.abs(pcm))) if len(pcm) else 0.0
    peak_dbfs = round(float(20.0 * np.log10(max(peak, 1e-8))), 2)
    verdict = "good" if q.ok and q.score >= 75 else ("fair" if q.ok or q.score >= 50 else "poor")
    out = {
        "ok": bool(q.ok),
        "verdict": verdict,
        "score": float(q.score),
        "snr_db": float(q.snr_db),
        "clipping_ratio": float(q.clipping_ratio),
        "clipping_pct": round(float(q.clipping_ratio) * 100.0, 3),
        "speech_seconds": float(q.speech_seconds),
        "total_seconds": round(total, 2),
        "bandwidth_hz": float(q.bandwidth_hz),
        "rms_db": float(q.rms_db),
        "peak_dbfs": peak_dbfs,
        "reason_codes": list(q.reason_codes),
        "message": q.human_message,
        "tips": _tips(q, float(q.rms_db), peak_dbfs, min_sec),
        "targets": {
            "min_snr_db": float(cfg["audio"]["min_snr_db"]),
            "max_clipping_ratio": float(cfg["audio"]["max_clipping_ratio"]),
            "min_bandwidth_hz": float(cfg["audio"]["min_bandwidth_hz"]),
            "min_speech_seconds": min_sec,
        },
        "persisted": False,
    }
    del pcm, vad
    return out
