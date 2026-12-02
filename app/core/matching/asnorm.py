"""
app/core/matching/asnorm.py
Adaptive Symmetric Score Normalization (AS-Norm / S-Norm) using an impostor cohort.
Cohort embeddings are built offline by scripts/build_cohort.py and stored in data/cohort/cohort.npz.
"""
import os
from typing import List, Optional, Tuple

import numpy as np

from app.config.settings import get_config, resolve_path
from app.core.embedding.embedder import l2_normalize
from app.core.matching.scoring import CandidateScore

_cohort_cache = {"path": None, "mtime": None, "matrix": None}


def load_cohort(cohort_path: Optional[str] = None) -> Optional[np.ndarray]:
    """Load L2-normalized impostor cohort matrix (N x D) from disk, reloading on update."""
    cfg = get_config()["matching"]
    path = resolve_path(cohort_path or cfg.get("asnorm_cohort_file", "data/cohort/cohort.npz"))
    if not os.path.exists(path):
        return None
    mtime = os.path.getmtime(path)
    if _cohort_cache["path"] == path and _cohort_cache["mtime"] == mtime:
        return _cohort_cache["matrix"]
    data = np.load(path)
    mat = data["embeddings"].astype(np.float32)
    if mat.ndim != 2 or mat.shape[0] < 3:
        return None
    # Ensure rows are L2 normalized
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    mat = mat / np.maximum(norms, 1e-12)
    _cohort_cache.update({"path": path, "mtime": mtime, "matrix": mat})
    return mat


def compute_top_k_stats(vec: np.ndarray, cohort: np.ndarray, top_k: int) -> Tuple[float, float]:
    """Mean and std of top-K highest impostor cohort similarities for adaptive S-norm."""
    v = l2_normalize(vec)
    sims = cohort @ v
    k = min(max(3, int(top_k)), len(sims))
    top_sims = np.sort(sims)[-k:]
    mu = float(np.mean(top_sims))
    sigma = max(float(np.std(top_sims)), 0.03)  # guard against zero-variance collapse
    return mu, sigma


def apply_asnorm_to_candidates(
    probe: np.ndarray,
    candidates: List[CandidateScore],
    cohort: Optional[np.ndarray] = None,
) -> List[CandidateScore]:
    """
    Apply Adaptive S-Norm to each candidate score when cohort is present and enabled.
    Re-sorts candidates descending by final_score.
    """
    cfg = get_config()["matching"]
    if not cfg.get("asnorm_enabled", True) or not candidates:
        return candidates

    cohort_mat = cohort if cohort is not None else load_cohort()
    if cohort_mat is None or cohort_mat.shape[0] < 3:
        for c in candidates:
            c.final_score = c.raw_score
            c.asnorm_applied = False
        return candidates

    top_k = int(cfg.get("asnorm_top_k", 15))
    blend = float(cfg.get("asnorm_blend", 0.25))
    z_center = float(cfg.get("asnorm_z_center", 1.8))
    z_scale = max(float(cfg.get("asnorm_z_scale", 1.6)), 0.2)
    min_raw_for_boost = float(cfg.get("asnorm_min_raw_for_boost", 0.48))
    mu_probe, std_probe = compute_top_k_stats(probe, cohort_mat, top_k)

    for c in candidates:
        mu_enr, std_enr = compute_top_k_stats(c.template.centroid, cohort_mat, top_k)
        z = 0.5 * (
            (c.raw_score - mu_enr) / std_enr
            + (c.raw_score - mu_probe) / std_probe
        )
        # Shifted sigmoid prevents zero/low z-scores from inflating weak impostors
        asnorm_prob = float(1.0 / (1.0 + np.exp(-(z - z_center) / z_scale)))
        blended = (1.0 - blend) * c.raw_score + blend * asnorm_prob
        if c.raw_score < min_raw_for_boost:
            blended = min(blended, c.raw_score)
        c.asnorm_z = round(float(z), 4)
        c.asnorm_applied = True
        c.final_score = round(float(blended), 6)

    candidates.sort(key=lambda c: c.final_score, reverse=True)
    return candidates
