"""
app/core/matching/calibration.py
Biometric calibration metrics (FAR, FRR, EER, minDCF, DET curve) and
quality-aware / per-device threshold computation.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np

from app.config.settings import get_config, get_device_threshold


@dataclass
class CalibrationMetrics:
    eer: float
    eer_threshold: float
    min_dcf: float
    min_dcf_threshold: float
    threshold_at_target_far: float
    far_at_target: float
    frr_at_target: float
    thresholds: List[float]
    fars: List[float]
    frrs: List[float]


def compute_biometric_metrics(
    genuine_scores: List[float],
    impostor_scores: List[float],
    target_far: Optional[float] = None,
    p_target: Optional[float] = None,
    c_miss: Optional[float] = None,
    c_fa: Optional[float] = None,
) -> CalibrationMetrics:
    """
    Compute exact FAR, FRR, EER, minDCF, and threshold for target FAR
    from lists of genuine and impostor similarity scores.
    """
    if not genuine_scores or not impostor_scores:
        raise ValueError("Both genuine_scores and impostor_scores must be non-empty.")

    cfg = get_config()["matching"]
    t_far = float(cfg.get("target_far", 0.01) if target_far is None else target_far)
    p_t = float(cfg.get("min_dcf_p_target", 0.05) if p_target is None else p_target)
    cm = float(cfg.get("min_dcf_c_miss", 1.0) if c_miss is None else c_miss)
    cf = float(cfg.get("min_dcf_c_fa", 1.0) if c_fa is None else c_fa)

    gen = np.asarray(genuine_scores, dtype=np.float64)
    imp = np.asarray(impostor_scores, dtype=np.float64)

    all_scores = np.concatenate([gen, imp])
    low, high = float(np.min(all_scores)) - 0.02, float(np.max(all_scores)) + 0.02
    thresholds = np.linspace(low, high, 400)

    fars: List[float] = []
    frrs: List[float] = []
    dcfs: List[float] = []
    norm_factor = min(cm * p_t, cf * (1.0 - p_t))

    for th in thresholds:
        far = float(np.mean(imp >= th))
        frr = float(np.mean(gen < th))
        dcf = (cm * frr * p_t + cf * far * (1.0 - p_t)) / max(norm_factor, 1e-12)
        fars.append(far)
        frrs.append(frr)
        dcfs.append(dcf)

    fars_arr = np.asarray(fars)
    frrs_arr = np.asarray(frrs)
    dcfs_arr = np.asarray(dcfs)

    # EER: point where |FAR - FRR| is minimized
    eer_idx = int(np.argmin(np.abs(fars_arr - frrs_arr)))
    eer = float((fars_arr[eer_idx] + frrs_arr[eer_idx]) / 2.0)
    eer_th = float(thresholds[eer_idx])

    # minDCF
    dcf_idx = int(np.argmin(dcfs_arr))
    min_dcf = float(dcfs_arr[dcf_idx])
    min_dcf_th = float(thresholds[dcf_idx])

    # Threshold meeting FAR <= target_far with minimal FRR
    valid = np.where(fars_arr <= t_far)[0]
    if len(valid) > 0:
        best_idx = int(valid[np.argmin(frrs_arr[valid])])
    else:
        best_idx = int(np.argmin(fars_arr))

    return CalibrationMetrics(
        eer=round(eer, 4),
        eer_threshold=round(eer_th, 4),
        min_dcf=round(min_dcf, 4),
        min_dcf_threshold=round(min_dcf_th, 4),
        threshold_at_target_far=round(float(thresholds[best_idx]), 4),
        far_at_target=round(float(fars_arr[best_idx]), 4),
        frr_at_target=round(float(frrs_arr[best_idx]), 4),
        thresholds=[round(float(x), 4) for x in thresholds[::4]],
        fars=[round(float(x), 4) for x in fars_arr[::4]],
        frrs=[round(float(x), 4) for x in frrs_arr[::4]],
    )


def resolve_quality_aware_thresholds(
    device_key: Optional[str],
    quality_score: float,
    user_adaptive_offset: float = 0.0,
) -> Dict[str, float]:
    """
    Return (accept_threshold, step_up_threshold, min_margin) adjusted for device profile
    and audio quality (low quality widens the uncertain STEP_UP band instead of forcing ACCEPT).
    """
    m_cfg = get_config()["matching"]
    dev = get_device_threshold(device_key)

    base_accept = float(dev.get("similarity_threshold", m_cfg["similarity_threshold"])) + user_adaptive_offset
    step_up = float(m_cfg.get("step_up_threshold", base_accept - 0.08))
    min_margin = float(m_cfg.get("min_margin_vs_second_best", 0.05))
    q_cutoff = float(m_cfg.get("quality_low_cutoff", 65))
    band = float(m_cfg.get("quality_uncertain_band", 0.06))

    quality_widened = False
    if quality_score < q_cutoff:
        # Low-quality audio widens the uncertain band: stricter direct ACCEPT, softer STEP_UP floor
        base_accept += band * 0.5
        step_up -= band * 0.5
        quality_widened = True

    return {
        "accept_threshold": round(base_accept, 4),
        "step_up_threshold": round(step_up, 4),
        "min_margin": round(min_margin, 4),
        "quality_widened": quality_widened,
    }
