"""
app/core/audio/preprocess.py
End-to-end audio preprocessing pipeline:
decode -> quality probe -> noise reduction -> Silero VAD -> quality gate -> loudness norm.
"""
from dataclasses import dataclass
from typing import Optional

import numpy as np

from app.config.settings import get_config
from app.core.audio.decode import decode_audio_bytes, normalize_loudness
from app.core.audio.vad import detect_speech, VADResult
from app.core.audio.quality import QualityReport, evaluate_quality


@dataclass
class PreprocessedAudio:
    raw_audio: np.ndarray       # decoded 16 kHz mono before denoise
    clean_audio: np.ndarray     # denoised & normalized full signal (good for ASR / Whisper)
    speech_audio: np.ndarray    # VAD-filtered & normalized voiced speech (good for ECAPA embedding)
    sample_rate: int
    vad: VADResult
    quality: QualityReport


def _highpass_filter(audio: np.ndarray, sr: int = 16000, cutoff_hz: float = 80.0) -> np.ndarray:
    """Remove sub-80 Hz AC/fan/desk rumble without affecting speech harmonics."""
    if len(audio) < 64:
        return audio.astype(np.float32)
    try:
        from scipy.signal import butter, sosfilt
        sos = butter(4, cutoff_hz / (0.5 * sr), btype="highpass", output="sos")
        return np.asarray(sosfilt(sos, audio), dtype=np.float32)
    except Exception:
        return audio.astype(np.float32)


def apply_noise_reduction(audio: np.ndarray, sr: int = 16000) -> np.ndarray:
    """Apply sub-80 Hz rumble removal + stationary spectral gating via noisereduce (CPU-safe)."""
    hp = _highpass_filter(audio, sr=sr)
    if len(hp) < sr // 4:
        return hp
    try:
        import noisereduce as nr
        reduced = nr.reduce_noise(y=hp, sr=sr, stationary=True, prop_decrease=0.80)
        return np.asarray(reduced, dtype=np.float32)
    except Exception:
        return hp.astype(np.float32)


def process_audio_bytes(
    data: bytes,
    filename: str = "audio.webm",
    min_speech_seconds: Optional[float] = None,
    quality_threshold: Optional[float] = None,
    denoise: Optional[bool] = None,
) -> PreprocessedAudio:
    """
    Decode, denoise, run VAD, score quality, and return normalized clean speech.
    """
    cfg = get_config()["audio"]
    sr = int(cfg["target_sample_rate"])
    do_denoise = bool(cfg["noise_reduce_enabled"] if denoise is None else denoise)

    raw_audio, sr = decode_audio_bytes(data, filename=filename, target_sr=sr)

    # First run VAD on mildly filtered audio (or raw if clean)
    denoised = apply_noise_reduction(raw_audio, sr=sr) if do_denoise else raw_audio
    vad_res = detect_speech(denoised, sr=sr)

    # Evaluate quality using raw_audio (so clipping/SNR aren't masked) + VAD speech segments
    quality = evaluate_quality(
        raw_audio=raw_audio,
        speech_audio=vad_res.speech_audio,
        speech_mask=vad_res.mask,
        sr=sr,
        min_speech_seconds=min_speech_seconds,
        quality_threshold=quality_threshold,
    )

    target_rms_db = float(cfg["target_rms_db"])
    clean_norm = normalize_loudness(denoised, target_rms_db=target_rms_db)
    speech_norm = normalize_loudness(vad_res.speech_audio, target_rms_db=target_rms_db)

    return PreprocessedAudio(
        raw_audio=raw_audio,
        clean_audio=clean_norm,
        speech_audio=speech_norm,
        sample_rate=sr,
        vad=vad_res,
        quality=quality,
    )
