"""
app/core/security/antispoof.py
Anti-spoofing risk estimator fusing:
  1. Replay detection flag (instant high risk)
  2. Optional local free AASIST ONNX model (if weights are placed at data/models/aasist.onnx)
  3. Acoustic heuristic checks (loudspeaker HF attenuation, unnatural zero-floor noise, tonal flatness)

Honest limitation: Modern neural voice cloning and high-end studio playback can defeat
lightweight local checks. Do not rely on voice alone for critical/financial actions.
"""
import os
import threading
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np

from app.config.settings import get_config, resolve_path

_aasist_lock = threading.Lock()
_aasist_session = None


def _get_aasist_session():
    """Load optional free MIT-licensed AASIST ONNX model if present on local disk."""
    global _aasist_session
    cfg = get_config()["antispoof"]
    path = resolve_path(cfg.get("aasist_onnx_path", "data/models/aasist.onnx"))
    if not os.path.exists(path):
        return None
    if _aasist_session is None:
        with _aasist_lock:
            if _aasist_session is None:
                import onnxruntime as ort
                _aasist_session = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
    return _aasist_session


@dataclass
class AntispoofResult:
    spoof_risk: float          # 0.0 (live human) .. 1.0 (spoofed / replayed)
    risk_level: str            # LOW | MEDIUM | HIGH
    triggers: List[str] = field(default_factory=list)
    model_used: str = "acoustic_rules_v1"


def evaluate_spoof_risk(
    raw_audio: np.ndarray,
    speech_audio: np.ndarray,
    sr: int = 16000,
    is_replay: bool = False,
) -> AntispoofResult:
    """Estimate spoofing / replay risk in [0.0, 1.0]."""
    cfg = get_config()["antispoof"]
    if not cfg.get("enabled", True):
        return AntispoofResult(spoof_risk=0.0, risk_level="LOW", model_used="disabled")

    low_th = float(cfg.get("low_risk_threshold", 0.35))
    high_th = float(cfg.get("high_risk_threshold", 0.72))

    triggers: List[str] = []
    risk = 0.0

    if is_replay:
        triggers.append("AUDIO_REPLAY_MATCH")
        risk = max(risk, 0.92)

    target = speech_audio if len(speech_audio) >= int(sr * 0.5) else raw_audio
    if len(target) >= int(sr * 0.5):
        seg = target[: min(len(target), sr * 4)]
        win = np.hanning(len(seg))
        power = np.abs(np.fft.rfft(seg * win)) ** 2
        freqs = np.fft.rfftfreq(len(seg), d=1.0 / sr)

        # 1. Loudspeaker playback often attenuates high-frequency speech harmonics (5.5k-7.8k Hz)
        mid_e = float(np.sum(power[(freqs >= 300) & (freqs <= 3400)])) + 1e-12
        hf_e = float(np.sum(power[(freqs >= 5500) & (freqs <= 7800)]))
        hf_ratio = hf_e / mid_e
        if hf_ratio < float(cfg.get("hf_cutoff_ratio_min", 0.004)):
            # Mild indicator alone (some cheap laptop mics also roll off ~5.5kHz)
            triggers.append("HF_SPECTRUM_ROLLOFF")
            risk += 0.22

        # 2. Spectral flatness anomaly (unusually tonal / vocoder artifact)
        geo_mean = float(np.exp(np.mean(np.log(power + 1e-12))))
        arith_mean = float(np.mean(power)) + 1e-12
        flatness = geo_mean / arith_mean
        if flatness < float(cfg.get("spectral_flatness_floor", 0.002)):
            triggers.append("LOW_SPECTRAL_FLATNESS")
            risk += 0.25

        # 3. Frame RMS variance (concatenated/synthetic frames can show abrupt zero transitions)
        frame_len = max(160, int(0.02 * sr))
        n_frames = len(seg) // frame_len
        if n_frames >= 10:
            frames = seg[: n_frames * frame_len].reshape(n_frames, frame_len)
            f_rms = np.sqrt(np.mean(frames ** 2, axis=1))
            near_exact_zeros = float(np.mean(f_rms < 1e-6))
            if near_exact_zeros > 0.35:
                triggers.append("DIGITAL_SILENCE_SPLICING")
                risk += 0.20

    model_used = "acoustic_rules_v1"
    session = _get_aasist_session()
    if session is not None and len(raw_audio) >= 16000:
        model_used = "aasist_onnx+rules"
        max_len = 64600
        x = raw_audio[:max_len]
        if len(x) < max_len:
            x = np.pad(x, (0, max_len - len(x)))
        inp_name = session.get_inputs()[0].name
        logits = session.run(None, {inp_name: x.reshape(1, -1).astype(np.float32)})[0]
        # Assume binary logit [spoof, bonafide] softmax
        exp = np.exp(logits[0] - np.max(logits[0]))
        probs = exp / np.sum(exp)
        spoof_prob = float(probs[0]) if len(probs) >= 2 else float(probs[0])
        risk = max(risk, 0.65 * spoof_prob + 0.35 * risk)
        if spoof_prob >= 0.6:
            triggers.append("AASIST_SYNTHETIC_SCORE")

    risk = round(float(np.clip(risk, 0.0, 1.0)), 4)
    level = "HIGH" if risk >= high_th else ("MEDIUM" if risk >= low_th else "LOW")

    return AntispoofResult(
        spoof_risk=risk,
        risk_level=level,
        triggers=triggers,
        model_used=model_used,
    )
