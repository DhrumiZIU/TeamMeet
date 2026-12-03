"""
app/core/audio/decode.py
Decode uploaded/recorded audio bytes (webm/opus/wav/mp3/ogg/m4a/aiff) into
mono 16 kHz float32 PCM via ffmpeg or soundfile, and securely delete temp files.
"""
import io
import os
import shutil
import subprocess
import tempfile
from typing import Tuple

import numpy as np
from app.core.lazy import lazy_module

# Deferred: libsndfile is only needed when audio is actually decoded, and
# find_ffmpeg()/secure_delete() are imported by routers that never decode.
sf = lazy_module("soundfile")
# Deferred: scipy is 99 MB and only resample_poly() below needs it.
signal = lazy_module("scipy.signal")

from app.config.settings import get_config, resolve_path


def _ffmpeg_limits() -> None:  # pragma: no cover - runs in the child process
    """Resource limits for the ffmpeg child (CPU seconds, output size, memory where the OS enforces it)."""
    import resource
    for lim, val in ((resource.RLIMIT_CPU, 60), (resource.RLIMIT_FSIZE, 512 * 1024 * 1024)):
        try:
            resource.setrlimit(lim, (val, val))
        except (ValueError, OSError):
            pass
    try:
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 ** 3, 2 * 1024 ** 3))  # ignored on macOS, enforced on Linux
    except (ValueError, OSError):
        pass


def find_ffmpeg() -> str:
    """Return path to system ffmpeg or bundled imageio-ffmpeg binary."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise RuntimeError(
            "ffmpeg not found on PATH and imageio-ffmpeg fallback unavailable."
        ) from exc


def secure_delete(path: str) -> None:
    """Overwrite file contents with zeros before unlinking so raw audio is not left on disk."""
    try:
        if path and os.path.exists(path):
            size = os.path.getsize(path)
            if size > 0:
                with open(path, "r+b") as f:
                    f.write(b"\x00" * min(size, 1024 * 1024))
                    f.flush()
            os.unlink(path)
    except OSError:
        pass


def resample_audio(audio: np.ndarray, orig_sr: int, target_sr: int = 16000) -> np.ndarray:
    """Resample 1D float32 audio cleanly using polyphase filtering."""
    if orig_sr == target_sr or len(audio) == 0:
        return audio.astype(np.float32)
    gcd = np.gcd(int(orig_sr), int(target_sr))
    up = int(target_sr) // gcd
    down = int(orig_sr) // gcd
    resampled = signal.resample_poly(audio, up, down)
    return np.asarray(resampled, dtype=np.float32)


def normalize_loudness(audio: np.ndarray, target_rms_db: float = -20.0) -> np.ndarray:
    """Scale RMS loudness to target_rms_db with peak soft-limiting at [-0.99, 0.99]."""
    if len(audio) == 0:
        return audio.astype(np.float32)
    audio = audio.astype(np.float32)
    audio = audio - float(np.mean(audio))  # remove DC offset
    rms = float(np.sqrt(np.mean(audio ** 2)))
    if rms < 1e-8:
        return audio
    target_rms = 10.0 ** (target_rms_db / 20.0)
    gain = min(target_rms / rms, 20.0)  # cap extreme noise boost
    scaled = audio * gain
    peak = float(np.max(np.abs(scaled)))
    if peak > 0.99:
        scaled = scaled * (0.99 / peak)
    return scaled.astype(np.float32)


def decode_audio_bytes(
    data: bytes,
    filename: str = "audio.webm",
    target_sr: int | None = None,
) -> Tuple[np.ndarray, int]:
    """
    Decode raw uploaded audio bytes into (mono float32 numpy array, target_sr).
    Deletes any temporary files securely.
    """
    if not data:
        raise ValueError("Empty audio payload.")

    cfg = get_config()
    sr = int(target_sr or cfg["audio"]["target_sample_rate"])
    temp_dir = resolve_path(cfg["app"].get("temp_dir", "data/temp"))
    os.makedirs(temp_dir, exist_ok=True)

    # Fast path for standard WAV payloads
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".wav" or data[:4] == b"RIFF":
        try:
            pcm, orig_sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
            mono = np.mean(pcm, axis=1).astype(np.float32)
            if orig_sr != sr:
                mono = resample_audio(mono, orig_sr, sr)
            mono = mono - float(np.mean(mono)) if len(mono) else mono
            return np.clip(mono, -1.0, 1.0).astype(np.float32), sr
        except Exception:
            # Fall back to ffmpeg if malformed WAV container
            pass

    ffmpeg_exe = find_ffmpeg()
    in_path = ""
    out_path = ""
    try:
        suffix = ext if ext and len(ext) <= 10 else ".bin"
        with tempfile.NamedTemporaryFile(dir=temp_dir, suffix=suffix, delete=False) as tf_in:
            tf_in.write(data)
            in_path = tf_in.name

        out_path = in_path + ".wav"
        from app.config.settings import get_config as _gc
        max_secs = int(_gc().get("app", {}).get("max_audio_seconds", 900))
        cmd = [
            ffmpeg_exe,
            "-nostdin",
            "-y",
            "-loglevel", "error",
            "-protocol_whitelist", "file",      # never let a crafted container pull URLs/pipes
            "-i", in_path,
            "-t", str(max_secs),               # duration cap
            "-vn", "-sn", "-dn",               # audio only
            "-ac", "1",
            "-ar", str(sr),
            "-f", "wav",
            "-acodec", "pcm_s16le",
            out_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60,  # nosec B603 - argument list, no shell
                              stdin=subprocess.DEVNULL,
                              preexec_fn=_ffmpeg_limits if os.name == "posix" else None,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode != 0 or not os.path.exists(out_path):
            raise ValueError(f"Audio decode failed: {proc.stderr.strip() or 'invalid audio stream'}")

        pcm, read_sr = sf.read(out_path, dtype="float32", always_2d=False)
        if pcm.ndim > 1:
            pcm = np.mean(pcm, axis=1)
        pcm = pcm.astype(np.float32)
        if len(pcm) > 0:
            pcm = pcm - float(np.mean(pcm))
        return np.clip(pcm, -1.0, 1.0).astype(np.float32), int(read_sr)
    finally:
        secure_delete(in_path)
        secure_delete(out_path)
