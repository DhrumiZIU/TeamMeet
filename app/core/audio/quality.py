"""
app/core/audio/quality.py
Voice sample quality gate (0–100 score + structured reason codes):
checks silence, speech duration, clipping, SNR, bandwidth, and codec/tonal artifacts.
"""
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np

from app.config.settings import get_config


@dataclass
class QualityReport:
    score: float
    ok: bool
    reason_codes: List[str] = field(default_factory=list)
    human_message: str = "Quality OK"
    speech_seconds: float = 0.0
    total_seconds: float = 0.0
    snr_db: float = 0.0
    clipping_ratio: float = 0.0
    bandwidth_hz: float = 0.0
    rms_db: float = -100.0
    silence_only: bool = False
    suspicious_codec: bool = False


def estimate_snr_db(audio: np.ndarray, speech_mask: Optional[np.ndarray], sr: int = 16000) -> float:
    """
    Estimate SNR in dB by comparing voiced-frame RMS against noise-floor RMS.
    Falls back to frame percentile ratio when no explicit non-speech frames exist.
    """
    if len(audio) < int(sr * 0.05):
        return 0.0

    frame_len = max(160, int(0.02 * sr))
    n_frames = len(audio) // frame_len
    if n_frames < 2:
        return 0.0

    frames = audio[: n_frames * frame_len].reshape(n_frames, frame_len)
    frame_energy = np.mean(frames ** 2, axis=1) + 1e-12

    if speech_mask is not None and len(speech_mask) >= n_frames * frame_len:
        mask_frames = speech_mask[: n_frames * frame_len].reshape(n_frames, frame_len)
        voiced_idx = np.mean(mask_frames, axis=1) >= 0.5
        quiet_idx = ~voiced_idx
        if np.any(voiced_idx) and np.any(quiet_idx):
            sig_pow = float(np.median(frame_energy[voiced_idx]))
            noise_pow = float(np.percentile(frame_energy[quiet_idx], 25))
            return float(np.clip(10.0 * np.log10((sig_pow + 1e-12) / (noise_pow + 1e-12)), -10.0, 60.0))
        if np.any(voiced_idx):
            # Continuous speech with no silent pauses: measure micro-gaps between words cleanly
            sig_pow = float(np.percentile(frame_energy[voiced_idx], 80))
            noise_pow = float(np.percentile(frame_energy, 5))
            return float(np.clip(10.0 * np.log10((sig_pow + 1e-12) / (noise_pow + 1e-12)), -10.0, 60.0))

    sig_pow = float(np.percentile(frame_energy, 85))
    noise_pow = float(np.percentile(frame_energy, 15))
    return float(np.clip(10.0 * np.log10((sig_pow + 1e-12) / (noise_pow + 1e-12)), -10.0, 60.0))


def estimate_bandwidth_hz(audio: np.ndarray, sr: int = 16000) -> float:
    """Compute effective spectral bandwidth (95% cumulative energy roll-off frequency)."""
    if len(audio) < 512:
        return 0.0
    win = np.hanning(len(audio))
    spec = np.abs(np.fft.rfft(audio * win)) ** 2
    total_energy = float(np.sum(spec))
    if total_energy <= 1e-12:
        return 0.0
    freqs = np.fft.rfftfreq(len(audio), d=1.0 / sr)
    cdf = np.cumsum(spec) / total_energy
    idx = int(np.searchsorted(cdf, 0.95))
    idx = min(idx, len(freqs) - 1)
    return float(freqs[idx])


def detect_suspicious_artifacts(audio: np.ndarray, sr: int = 16000) -> bool:
    """
    Detect obvious synthetic sine-tones or ultra-compressed brickwall artifacts.
    Natural speech has rich harmonic+formant spread and non-degenerate spectral flatness.
    """
    if len(audio) < sr // 2:
        return False
    # Check extreme spectral concentration (e.g., pure sine wave test tone)
    seg = audio[: min(len(audio), sr * 3)]
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)))) + 1e-12
    power = spec ** 2
    peak_ratio = float(np.max(power) / (np.sum(power) + 1e-12))
    if peak_ratio > 0.72:
        return True
    # Brickwall codec cutoff check below 1500 Hz
    freqs = np.fft.rfftfreq(len(seg), d=1.0 / sr)
    low_e = float(np.sum(power[freqs <= 1500]))
    high_e = float(np.sum(power[(freqs > 1500) & (freqs <= 7500)]))
    if low_e > 0 and (high_e / (low_e + 1e-12)) < 1e-4:
        return True
    return False


def evaluate_quality(
    raw_audio: np.ndarray,
    speech_audio: np.ndarray,
    speech_mask: Optional[np.ndarray],
    sr: int = 16000,
    min_speech_seconds: Optional[float] = None,
    quality_threshold: Optional[float] = None,
) -> QualityReport:
    """Score audio quality 0-100 and emit deterministic reason codes."""
    cfg = get_config()
    a_cfg = cfg["audio"]
    e_cfg = cfg["enrollment"]

    min_sec = float(e_cfg["min_speech_seconds"] if min_speech_seconds is None else min_speech_seconds)
    q_thresh = float(e_cfg["quality_threshold"] if quality_threshold is None else quality_threshold)
    min_snr = float(a_cfg["min_snr_db"])
    clip_thresh = float(a_cfg["clipping_threshold"])
    max_clip = float(a_cfg["max_clipping_ratio"])
    min_bw = float(a_cfg["min_bandwidth_hz"])

    total_seconds = len(raw_audio) / float(sr) if sr > 0 else 0.0
    speech_seconds = len(speech_audio) / float(sr) if sr > 0 else 0.0

    rms = float(np.sqrt(np.mean(raw_audio ** 2))) if len(raw_audio) else 0.0
    rms_db = float(20.0 * np.log10(max(rms, 1e-8)))

    reasons: List[str] = []
    silence_only = rms < 1e-4 or len(raw_audio) == 0
    if silence_only:
        reasons.append("SILENCE_ONLY")
        return QualityReport(
            score=0.0,
            ok=False,
            reason_codes=reasons,
            human_message="Recording contains silence only. Please check your microphone.",
            speech_seconds=0.0,
            total_seconds=round(total_seconds, 3),
            rms_db=round(rms_db, 2),
            silence_only=True,
        )

    clipping_ratio = float(np.mean(np.abs(raw_audio) >= clip_thresh))
    if clipping_ratio > max_clip:
        reasons.append("CLIPPING")

    snr_db = estimate_snr_db(raw_audio, speech_mask, sr=sr)
    if snr_db < min_snr:
        reasons.append("LOW_SNR")

    target_for_spec = speech_audio if len(speech_audio) >= 512 else raw_audio
    bandwidth_hz = estimate_bandwidth_hz(target_for_spec, sr=sr)
    if bandwidth_hz < min_bw:
        reasons.append("NARROW_BANDWIDTH")

    suspicious = detect_suspicious_artifacts(target_for_spec, sr=sr)
    if suspicious:
        reasons.append("SUSPICIOUS_ARTIFACTS")

    if speech_seconds < min_sec:
        reasons.append("TOO_SHORT_SPEECH")

    # Composite quality score 0..100
    dur_score = min(1.0, speech_seconds / max(min_sec, 0.1)) * 30.0
    snr_score = np.clip((snr_db - 4.0) / 22.0, 0.0, 1.0) * 35.0
    clip_score = max(0.0, 1.0 - (clipping_ratio / max(max_clip * 2.0, 1e-4))) * 15.0
    bw_score = np.clip((bandwidth_hz - 1200.0) / 4800.0, 0.0, 1.0) * 20.0
    composite = float(round(np.clip(dur_score + snr_score + clip_score + bw_score, 0.0, 100.0), 1))
    if suspicious:
        composite = min(composite, 35.0)

    if composite < q_thresh and not reasons:
        reasons.append("LOW_QUALITY_SCORE")

    critical_failures = {"SILENCE_ONLY", "TOO_SHORT_SPEECH", "CLIPPING", "SUSPICIOUS_ARTIFACTS"}
    ok = (composite >= q_thresh) and not any(r in critical_failures for r in reasons)

    msg_map = {
        "SILENCE_ONLY": "No sound detected.",
        "TOO_SHORT_SPEECH": f"Speech too short ({speech_seconds:.1f}s detected, need {min_sec:.1f}s).",
        "CLIPPING": "Audio is clipping (too loud). Move slightly back from the microphone.",
        "LOW_SNR": f"Too much background noise (SNR {snr_db:.1f} dB). Move to a quieter place.",
        "NARROW_BANDWIDTH": f"Narrow microphone bandwidth ({bandwidth_hz:.0f} Hz).",
        "SUSPICIOUS_ARTIFACTS": "Suspicious non-speech or compressed audio artifacts detected.",
        "LOW_QUALITY_SCORE": f"Audio quality score {composite:.0f}/100 is below threshold ({q_thresh:.0f}).",
    }
    human_message = "Quality OK" if ok else " ".join(msg_map.get(r, r) for r in reasons)

    return QualityReport(
        score=composite,
        ok=ok,
        reason_codes=reasons,
        human_message=human_message,
        speech_seconds=round(speech_seconds, 3),
        total_seconds=round(total_seconds, 3),
        snr_db=round(snr_db, 2),
        clipping_ratio=round(clipping_ratio, 5),
        bandwidth_hz=round(bandwidth_hz, 1),
        rms_db=round(rms_db, 2),
        silence_only=False,
        suspicious_codec=suspicious,
    )
