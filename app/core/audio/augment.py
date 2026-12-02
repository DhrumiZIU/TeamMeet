"""
app/core/audio/augment.py
Audio perturbation utilities for scripts/robustness_test.py:
SNR noise injection, simulated room reverb, codec compression, gain/volume scaling.
"""
import io
import os
import subprocess
import tempfile

import numpy as np
import soundfile as sf

from app.core.audio.decode import find_ffmpeg, secure_delete


def add_noise_at_snr(
    audio: np.ndarray,
    snr_db: float,
    noise_type: str = "white",
    seed: int = 42,
) -> np.ndarray:
    """Mix synthetic noise into audio to hit exact target SNR in dB."""
    if len(audio) == 0:
        return audio
    rng = np.random.default_rng(seed)
    if noise_type == "pink":
        white = rng.standard_normal(len(audio))
        # Simple 1/f filter approximation
        b = np.array([0.049922035, -0.095993537, 0.050612699, -0.004408786])
        a = np.array([1.0, -2.494956002, 2.017265875, -0.522189400])
        from scipy import signal
        noise = signal.lfilter(b, a, white)
    else:
        noise = rng.standard_normal(len(audio))

    sig_power = float(np.mean(audio ** 2)) + 1e-12
    noise_power = float(np.mean(noise ** 2)) + 1e-12
    target_noise_power = sig_power / (10.0 ** (snr_db / 10.0))
    scaled_noise = noise * np.sqrt(target_noise_power / noise_power)
    mixed = audio + scaled_noise
    return np.clip(mixed, -1.0, 1.0).astype(np.float32)


def add_simple_reverb(audio: np.ndarray, sr: int = 16000, rt60_sec: float = 0.35, wet: float = 0.25) -> np.ndarray:
    """Convolve audio with an exponential decaying noise impulse response (simulated room reverb)."""
    if len(audio) == 0:
        return audio
    rng = np.random.default_rng(123)
    ir_len = max(16, int(sr * rt60_sec))
    t = np.linspace(0, rt60_sec, ir_len, endpoint=False)
    decay = np.exp(-6.91 * t / max(rt60_sec, 0.05))
    ir = rng.standard_normal(ir_len) * decay
    ir[0] = 1.0
    ir = ir / (np.linalg.norm(ir) + 1e-8)

    from scipy import signal
    wet_sig = signal.fftconvolve(audio, ir, mode="full")[: len(audio)]
    out = (1.0 - wet) * audio + wet * wet_sig
    peak = float(np.max(np.abs(out)))
    if peak > 0.99:
        out = out * (0.99 / peak)
    return out.astype(np.float32)


def scale_volume_db(audio: np.ndarray, gain_db: float) -> np.ndarray:
    """Simulate whisper (negative gain) or loud speech (positive gain)."""
    factor = 10.0 ** (gain_db / 20.0)
    return np.clip(audio * factor, -1.0, 1.0).astype(np.float32)


def apply_codec_compression(audio: np.ndarray, sr: int = 16000, codec: str = "libopus", bitrate: str = "24k") -> np.ndarray:
    """Round-trip audio through lossy ffmpeg codec (Opus or MP3) and decode back to 16 kHz float32."""
    ffmpeg = find_ffmpeg()
    in_wav = ""
    comp_path = ""
    out_wav = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            in_wav = tf.name
        sf.write(in_wav, audio, sr)

        ext = ".ogg" if "opus" in codec else ".mp3"
        comp_path = in_wav + ext
        out_wav = in_wav + ".out.wav"

        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", in_wav, "-c:a", codec, "-b:a", bitrate, comp_path],
            check=True, capture_output=True, timeout=20, creationflags=no_win,
        )
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", comp_path, "-ac", "1", "-ar", str(sr), out_wav],
            check=True, capture_output=True, timeout=20, creationflags=no_win,
        )
        pcm, _ = sf.read(out_wav, dtype="float32")
        return pcm.astype(np.float32)
    finally:
        secure_delete(in_wav)
        secure_delete(comp_path)
        secure_delete(out_wav)
