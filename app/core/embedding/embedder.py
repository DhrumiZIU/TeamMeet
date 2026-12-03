"""
app/core/embedding/embedder.py
Extract L2-normalized speaker embeddings (ECAPA-TDNN + optional fusion),
compute centroids, and verify intra-user consistency across enrollment samples.
"""
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
from app.core.lazy import lazy_module

# Deferred: ~250 MB of RSS that only the embedding functions below need.
torch = lazy_module("torch")

from app.config.settings import get_config
from app.core.embedding.model_loader import get_ecapa_model, get_fusion_model


@dataclass
class ExtractedEmbedding:
    vector: np.ndarray              # L2-normalized 192-d float32 vector
    fusion_vector: Optional[np.ndarray]  # optional L2-normalized secondary vector
    model_version: str
    split_consistency: float = 1.0  # head vs tail similarity (detects mixed speakers/noise)


def l2_normalize(vec: np.ndarray) -> np.ndarray:
    vec = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    if norm < 1e-12:
        return vec
    return (vec / norm).astype(np.float32)


def extract_embedding(speech_audio: np.ndarray, sr: int = 16000) -> ExtractedEmbedding:
    """
    Extract L2-normalized speaker embedding from cleaned 16 kHz voiced audio.
    For audio >= 3.2s, computes multi-window TTA (full + head 58% + tail 58%)
    and head-vs-tail split consistency to catch mixed speakers or noise bursts.
    """
    if len(speech_audio) < int(sr * 0.5):
        raise ValueError("Speech audio too short to extract speaker embedding.")

    cfg = get_config()["embedding"]
    clf = get_ecapa_model()
    arr = np.asarray(speech_audio, dtype=np.float32)
    wav_tensor = torch.from_numpy(arr).unsqueeze(0)

    with torch.no_grad():
        raw_emb = clf.encode_batch(wav_tensor)
    full_vec = l2_normalize(raw_emb.squeeze().cpu().numpy())
    split_consistency = 1.0

    # Test-time multi-window averaging + temporal split consistency on utterances >= 3.2s
    if len(arr) >= int(sr * 3.2):
        win = int(len(arr) * 0.58)
        head_t = torch.from_numpy(arr[:win]).unsqueeze(0)
        tail_t = torch.from_numpy(arr[-win:]).unsqueeze(0)
        with torch.no_grad():
            h_vec = l2_normalize(clf.encode_batch(head_t).squeeze().cpu().numpy())
            t_vec = l2_normalize(clf.encode_batch(tail_t).squeeze().cpu().numpy())
        split_consistency = round(float(np.dot(h_vec, t_vec)), 4)
        vec = l2_normalize(0.50 * full_vec + 0.25 * h_vec + 0.25 * t_vec)
    else:
        vec = full_vec

    fusion_vec = None
    fusion_clf = get_fusion_model()
    if fusion_clf is not None:
        with torch.no_grad():
            f_emb = fusion_clf.encode_batch(wav_tensor)
        fusion_vec = l2_normalize(f_emb.squeeze().cpu().numpy())

    return ExtractedEmbedding(
        vector=vec,
        fusion_vector=fusion_vec,
        model_version=str(cfg.get("model_version", "ecapa-voxceleb-v1")),
        split_consistency=split_consistency,
    )


def compute_centroid(vectors: List[np.ndarray]) -> np.ndarray:
    """Compute L2-normalized centroid vector across multiple sample embeddings."""
    if not vectors:
        raise ValueError("Cannot compute centroid from empty vector list.")
    stacked = np.stack([l2_normalize(v) for v in vectors], axis=0)
    mean_vec = np.mean(stacked, axis=0)
    return l2_normalize(mean_vec)


def check_sample_consistency(
    candidate: np.ndarray,
    existing_samples: List[np.ndarray],
    threshold: Optional[float] = None,
) -> Tuple[bool, float]:
    """
    Verify that a newly recorded enrollment sample sounds consistent with the
    user's earlier enrollment samples (rejects accidental wrong-speaker or corrupted takes).
    Returns (is_consistent, avg_similarity).
    """
    if not existing_samples:
        return True, 1.0

    cfg = get_config()["enrollment"]
    min_sim = float(cfg.get("consistency_threshold", 0.40) if threshold is None else threshold)

    cand_norm = l2_normalize(candidate)
    sims = [float(np.dot(cand_norm, l2_normalize(prev))) for prev in existing_samples]
    avg_sim = float(np.mean(sims))
    return (avg_sim >= min_sim), round(avg_sim, 4)
