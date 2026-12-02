"""
tests/spoof/test_replay_and_antispoof.py
Tests for replay fingerprinting, rule/model anti-spoofing, and expiring single-use liveness challenges.
"""
import io
import os
import subprocess

import numpy as np
import soundfile as sf

from app.core.audio.decode import find_ffmpeg
from app.core.security.antispoof import evaluate_spoof_risk
from app.core.security.replay import compute_audio_fingerprint


def test_fingerprint_consistency_and_distinctness():
    sr = 16000
    t = np.linspace(0, 4.0, sr * 4, endpoint=False)
    sig1 = (0.25 * np.sin(2 * np.pi * 240 * t) + 0.1 * np.sin(2 * np.pi * 620 * t)).astype(np.float32)
    sig2 = (0.25 * np.sin(2 * np.pi * 410 * t) + 0.1 * np.cos(2 * np.pi * 1100 * t)).astype(np.float32)

    fp1_a = compute_audio_fingerprint(sig1, sr=sr)
    fp1_b = compute_audio_fingerprint(sig1 * 0.7, sr=sr)  # amplitude-scaled replay still matches!
    fp2 = compute_audio_fingerprint(sig2, sr=sr)

    assert fp1_a == fp1_b
    assert fp1_a != fp2


def test_antispoof_flags_replay_and_artifacts():
    sr = 16000
    t = np.linspace(0, 4.0, sr * 4, endpoint=False)
    # Natural-like broadband modulated noise/harmonics
    rng = np.random.default_rng(7)
    clean_speech_like = (
        0.2 * np.sin(2 * np.pi * 220 * t)
        + 0.15 * np.sin(2 * np.pi * 1200 * t)
        + 0.08 * np.sin(2 * np.pi * 6200 * t)
        + 0.03 * rng.standard_normal(len(t))
    ).astype(np.float32)

    res_live = evaluate_spoof_risk(clean_speech_like, clean_speech_like, sr=sr, is_replay=False)
    assert res_live.risk_level == "LOW"
    assert res_live.spoof_risk < 0.35

    res_replay = evaluate_spoof_risk(clean_speech_like, clean_speech_like, sr=sr, is_replay=True)
    assert res_replay.risk_level == "HIGH"
    assert res_replay.spoof_risk >= 0.72
    assert "AUDIO_REPLAY_MATCH" in res_replay.triggers

    # Zero-spliced + bandlimited artifact
    spliced = np.zeros_like(clean_speech_like)
    spliced[: sr * 2] = 0.2 * np.sin(2 * np.pi * 400 * t[: sr * 2])
    res_art = evaluate_spoof_risk(spliced, spliced, sr=sr, is_replay=False)
    assert res_art.spoof_risk > res_live.spoof_risk
    assert len(res_art.triggers) >= 1
