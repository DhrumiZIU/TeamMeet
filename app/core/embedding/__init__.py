"""
app/core/embedding/__init__.py

Re-exports are resolved lazily (PEP 562); see app/services/__init__.py for why.
model_loader imports torch at module level, so eager re-export here forced the
ML stack on every consumer of this package.
"""
from importlib import import_module
from typing import Any

_EXPORTS = {
    "get_ecapa_model": "app.core.embedding.model_loader",
    "get_fusion_model": "app.core.embedding.model_loader",
    "get_whisper_model": "app.core.embedding.model_loader",
    "get_model_health": "app.core.embedding.model_loader",
    "ExtractedEmbedding": "app.core.embedding.embedder",
    "l2_normalize": "app.core.embedding.embedder",
    "extract_embedding": "app.core.embedding.embedder",
    "compute_centroid": "app.core.embedding.embedder",
    "check_sample_consistency": "app.core.embedding.embedder",
    "UserTemplate": "app.core.embedding.template_manager",
    "vec_to_encrypted_blob": "app.core.embedding.template_manager",
    "encrypted_blob_to_vec": "app.core.embedding.template_manager",
    "get_user_sample_vectors": "app.core.embedding.template_manager",
    "save_sample_embedding": "app.core.embedding.template_manager",
    "recompute_and_save_centroid": "app.core.embedding.template_manager",
    "load_enrolled_templates": "app.core.embedding.template_manager",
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
