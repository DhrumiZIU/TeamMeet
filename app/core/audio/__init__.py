"""
app/core/audio/__init__.py

Re-exports are resolved lazily (PEP 562); see app/services/__init__.py for why.
decode imports soundfile and vad imports torch at module level, so eager
re-export here forced the audio/ML stack on every consumer of this package.
"""
from importlib import import_module
from typing import Any

_EXPORTS = {
    "decode_audio_bytes": "app.core.audio.decode",
    "normalize_loudness": "app.core.audio.decode",
    "find_ffmpeg": "app.core.audio.decode",
    "secure_delete": "app.core.audio.decode",
    "detect_speech": "app.core.audio.vad",
    "VADResult": "app.core.audio.vad",
    "QualityReport": "app.core.audio.quality",
    "evaluate_quality": "app.core.audio.quality",
    "process_audio_bytes": "app.core.audio.preprocess",
    "PreprocessedAudio": "app.core.audio.preprocess",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    module_path = _EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_path), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_EXPORTS))
