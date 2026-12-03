"""
app/core/audio/vad.py
Voice Activity Detection (VAD) powered by Silero VAD (100% free & offline).
Returns active speech timestamps, clean speech-only audio, and duration metrics.
"""
import threading
from dataclasses import dataclass
from typing import List, Dict

import numpy as np
from app.core.lazy import lazy_module

# Deferred: only detect_speech()/get_vad_model() need torch, but this
# module is reached via preprocess by routers that never run VAD.
torch = lazy_module("torch")

from app.config.settings import get_config

_vad_lock = threading.Lock()
_vad_model = None


def get_vad_model():
    """Thread-safe lazy singleton loader for Silero VAD."""
    global _vad_model
    if _vad_model is None:
        with _vad_lock:
            if _vad_model is None:
                from silero_vad import load_silero_vad
                _vad_model = load_silero_vad()
    return _vad_model


@dataclass
class VADResult:
    segments: List[Dict[str, float]]  # [{"start_sec": ..., "end_sec": ...}]
    speech_audio: np.ndarray
    speech_seconds: float
    total_seconds: float
    speech_ratio: float
    mask: np.ndarray


def detect_speech(
    audio: np.ndarray,
    sr: int = 16000,
    threshold: float | None = None,
    min_speech_ms: int | None = None,
) -> VADResult:
    """Run Silero VAD on 16 kHz mono float32 audio and extract voiced segments."""
    cfg = get_config()["audio"]
    thresh = float(cfg["vad_threshold"] if threshold is None else threshold)
    min_ms = int(cfg["vad_min_speech_ms"] if min_speech_ms is None else min_speech_ms)

    total_samples = len(audio)
    total_seconds = total_samples / float(sr) if sr > 0 else 0.0
    if total_samples == 0:
        return VADResult([], np.zeros(0, dtype=np.float32), 0.0, 0.0, 0.0, np.zeros(0, dtype=bool))

    from silero_vad import get_speech_timestamps

    model = get_vad_model()
    wav_tensor = torch.from_numpy(audio.astype(np.float32))
    with _vad_lock:
        timestamps = get_speech_timestamps(
            wav_tensor,
            model,
            sampling_rate=sr,
            threshold=thresh,
            min_speech_duration_ms=min_ms,
            min_silence_duration_ms=150,
            speech_pad_ms=60,
        )

    mask = np.zeros(total_samples, dtype=bool)
    segments: List[Dict[str, float]] = []
    chunks: List[np.ndarray] = []

    for ts in timestamps:
        s = max(0, int(ts["start"]))
        e = min(total_samples, int(ts["end"]))
        if e > s:
            mask[s:e] = True
            segments.append({"start_sec": round(s / sr, 3), "end_sec": round(e / sr, 3)})
            chunks.append(audio[s:e])

    speech_audio = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, dtype=np.float32)
    speech_seconds = len(speech_audio) / float(sr)
    speech_ratio = (speech_seconds / total_seconds) if total_seconds > 0 else 0.0

    return VADResult(
        segments=segments,
        speech_audio=speech_audio,
        speech_seconds=round(speech_seconds, 3),
        total_seconds=round(total_seconds, 3),
        speech_ratio=round(speech_ratio, 3),
        mask=mask,
    )
