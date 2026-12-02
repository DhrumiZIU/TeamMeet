"""
app/core/matching/scoring.py
Cosine similarity scoring between probe embedding and enrolled UserTemplates
(combining centroid similarity and per-sample similarity).
Supports vectorized matrix scoring for fast CPU lookup.
"""
from dataclasses import dataclass
from typing import List

import numpy as np

from app.config.settings import get_config
from app.core.embedding.embedder import l2_normalize
from app.core.embedding.template_manager import UserTemplate


@dataclass
class CandidateScore:
    template: UserTemplate
    raw_score: float       # weighted combination of centroid + sample max/top2
    centroid_score: float
    sample_score: float
    best_sample_score: float = 0.0
    sample_pass_ratio: float = 1.0
    asnorm_z: float = 0.0
    asnorm_applied: bool = False
    final_score: float = 0.0


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(l2_normalize(a), l2_normalize(b)))


def score_against_template(probe: np.ndarray, template: UserTemplate) -> CandidateScore:
    """Compute centroid + top-sample weighted similarity + sample consensus against one enrolled speaker."""
    cfg = get_config()["matching"]
    w_c = float(cfg.get("centroid_weight", 0.65))
    w_s = float(cfg.get("sample_weight", 0.35))
    total_w = max(w_c + w_s, 1e-8)

    p = l2_normalize(probe)
    c_score = float(np.dot(p, l2_normalize(template.centroid)))

    if template.samples:
        sample_mat = np.stack([l2_normalize(s) for s in template.samples], axis=0)
        sims = np.sort(sample_mat @ p)[::-1]
        best_sample = float(sims[0])
        pass_ratio = float(np.mean(sims >= float(cfg.get("min_sample_consensus_score", 0.52))))
        top_k = sims[: min(3, len(sims))]
        weights = np.array([0.50, 0.30, 0.20][: len(top_k)], dtype=np.float32)
        weights /= float(np.sum(weights))
        s_score = float(np.dot(top_k, weights))
    else:
        s_score = c_score
        best_sample = c_score
        pass_ratio = 1.0

    combined = (w_c * c_score + w_s * s_score) / total_w
    return CandidateScore(
        template=template,
        raw_score=round(float(combined), 6),
        centroid_score=round(c_score, 6),
        sample_score=round(s_score, 6),
        best_sample_score=round(best_sample, 6),
        sample_pass_ratio=round(pass_ratio, 4),
        final_score=round(float(combined), 6),
    )


def score_all_templates(
    probe: np.ndarray,
    templates: List[UserTemplate],
) -> List[CandidateScore]:
    """
    Score probe against all enrolled templates using vectorized matrix centroid pre-filter
    followed by detailed centroid+sample fusion, returned descending by raw_score.
    """
    if not templates:
        return []

    # Vectorized centroid matrix dot product (optional FAISS path when > 5000 users)
    p = l2_normalize(probe)
    if len(templates) > 5000:
        try:
            import faiss  # optional acceleration when user base > 5,000
            centroids = np.stack([t.centroid for t in templates], axis=0).astype(np.float32)
            index = faiss.IndexFlatIP(centroids.shape[1])
            index.add(centroids)
            _, idx = index.search(p.reshape(1, -1).astype(np.float32), min(200, len(templates)))
            subset = [templates[i] for i in idx[0] if i >= 0]
            scored = [score_against_template(p, t) for t in subset]
            scored.sort(key=lambda c: c.raw_score, reverse=True)
            return scored
        except ImportError:
            pass

    scored = [score_against_template(p, t) for t in templates]
    scored.sort(key=lambda c: c.raw_score, reverse=True)
    return scored
