"""
app/services/__init__.py

Re-exports are resolved lazily (PEP 562) rather than at import time.

Importing this package eagerly used to pull in whisper_service -> model_loader
-> torch, so merely reaching a sibling module such as
`app.services.meetings.settings_store` dragged in the whole ML stack. That made
torch-free deployments impossible even for routers that never touch audio.

`from app.services import transcribe_to_english` behaves exactly as before; the
ML import now happens on first attribute access instead of at package import.
"""
from importlib import import_module
from typing import Any

# attribute name -> submodule that defines it
_EXPORTS = {
    "transcribe_to_english": "app.services.whisper_service",
    "WhisperTranscription": "app.services.whisper_service",
    "summarize_work_update": "app.services.work_summarizer",
    "WorkSummaryResult": "app.services.work_summarizer",
    "ExtractedTaskItem": "app.services.work_summarizer",
    "extract_spoken_name_candidate": "app.services.work_summarizer",
    "match_user_by_spoken_name": "app.services.work_summarizer",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    module_path = _EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_path), name)
    globals()[name] = value  # cache so later lookups skip this hook
    return value


def __dir__():
    return sorted(set(globals()) | set(_EXPORTS))
