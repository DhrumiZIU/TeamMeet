"""app/core/embedding/__init__.py"""
from app.core.embedding.model_loader import get_ecapa_model, get_fusion_model, get_whisper_model, get_model_health
from app.core.embedding.embedder import (
    ExtractedEmbedding,
    l2_normalize,
    extract_embedding,
    compute_centroid,
    check_sample_consistency,
)
from app.core.embedding.template_manager import (
    UserTemplate,
    vec_to_encrypted_blob,
    encrypted_blob_to_vec,
    get_user_sample_vectors,
    save_sample_embedding,
    recompute_and_save_centroid,
    load_enrolled_templates,
)

__all__ = [
    "get_ecapa_model",
    "get_fusion_model",
    "get_whisper_model",
    "get_model_health",
    "ExtractedEmbedding",
    "l2_normalize",
    "extract_embedding",
    "compute_centroid",
    "check_sample_consistency",
    "UserTemplate",
    "vec_to_encrypted_blob",
    "encrypted_blob_to_vec",
    "get_user_sample_vectors",
    "save_sample_embedding",
    "recompute_and_save_centroid",
    "load_enrolled_templates",
]
