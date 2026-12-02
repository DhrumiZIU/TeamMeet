"""
tests/unit/test_audio_quality.py
Unit tests for audio decoding, loudness norm, quality gate rejections, and augmentations.
"""
import io
import numpy as np
import soundfile as sf

from app.core.audio.augment import add_noise_at_snr, add_simple_reverb, scale_volume_db
from app.core.audio.decode import decode_audio_bytes, normalize_loudness
from app.core.audio.quality import evaluate_quality


def _wav_bytes(samples: np.ndarray, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples.astype(np.float32), sr, format="WAV")
    return buf.getvalue()


def test_decode_wav_and_resample():
    sr_in = 44100
    t = np.linspace(0, 1.0, sr_in, endpoint=False)
    sig = 0.25 * np.sin(2 * np.pi * 220 * t)
    stereo = np.column_stack([sig, sig])
    buf = io.BytesIO()
    sf.write(buf, stereo.astype(np.float32), sr_in, format="WAV")

    pcm, sr_out = decode_audio_bytes(buf.getvalue(), filename="test.wav", target_sr=16000)
    assert sr_out == 16000
    assert pcm.ndim == 1
    assert abs(len(pcm) - 16000) <= 10


def test_quality_rejects_silence():
    silence = np.zeros(16000 * 6, dtype=np.float32)
    rep = evaluate_quality(silence, np.zeros(0, dtype=np.float32), None, sr=16000)
    assert not rep.ok
    assert rep.silence_only
    assert "SILENCE_ONLY" in rep.reason_codes


def test_quality_rejects_clipping():
    t = np.linspace(0, 6.0, 16000 * 6, endpoint=False)
    # Multi-tone clipped signal
    clipped = np.clip(2.8 * (np.sin(2 * np.pi * 300 * t) + 0.6 * np.sin(2 * np.pi * 1200 * t) + 0.4 * np.sin(2 * np.pi * 3100 * t)), -1.0, 1.0).astype(np.float32)
    rep = evaluate_quality(clipped, clipped, None, sr=16000, min_speech_seconds=5.0)
    assert not rep.ok
    assert "CLIPPING" in rep.reason_codes


def test_quality_rejects_short_speech():
    rng = np.random.default_rng(7)
    short = (rng.normal(0, 0.1, 16000 * 2)).astype(np.float32)
    rep = evaluate_quality(short, short, None, sr=16000, min_speech_seconds=5.0)
    assert not rep.ok
    assert "TOO_SHORT_SPEECH" in rep.reason_codes


def test_quality_rejects_pure_sine_artifact():
    t = np.linspace(0, 6.0, 16000 * 6, endpoint=False)
    sine = (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    rep = evaluate_quality(sine, sine, None, sr=16000, min_speech_seconds=5.0)
    assert not rep.ok
    assert rep.suspicious_codec
    assert "SUSPICIOUS_ARTIFACTS" in rep.reason_codes


def test_augmentations_preserve_length_and_snr():
    t = np.linspace(0, 2.0, 16000 * 2, endpoint=False)
    clean = (0.3 * np.sin(2 * np.pi * 250 * t)).astype(np.float32)
    noisy = add_noise_at_snr(clean, snr_db=10.0)
    reverb = add_simple_reverb(clean, sr=16000)
    quiet = scale_volume_db(clean, -12.0)
    assert len(noisy) == len(clean)
    assert len(reverb) == len(clean)
    assert float(np.sqrt(np.mean(quiet ** 2))) < float(np.sqrt(np.mean(clean ** 2)))


def test_normalize_loudness_target():
    t = np.linspace(0, 1.0, 16000, endpoint=False)
    sig = (0.01 * np.sin(2 * np.pi * 300 * t)).astype(np.float32)
    normed = normalize_loudness(sig, target_rms_db=-20.0)
    rms_db = 20.0 * np.log10(np.sqrt(np.mean(normed ** 2)))
    assert -21.5 < rms_db < -18.5
