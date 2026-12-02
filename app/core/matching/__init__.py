"""app/core/matching/__init__.py"""
from app.core.matching.scoring import CandidateScore, cosine_similarity, score_against_template, score_all_templates
from app.core.matching.asnorm import load_cohort, apply_asnorm_to_candidates
from app.core.matching.calibration import CalibrationMetrics, compute_biometric_metrics, resolve_quality_aware_thresholds
from app.core.matching.decision import DecisionResult, decide_identification, decide_verification, UNKNOWN_PROMPT_EN

__all__ = [
    "CandidateScore",
    "cosine_similarity",
    "score_against_template",
    "score_all_templates",
    "load_cohort",
    "apply_asnorm_to_candidates",
    "CalibrationMetrics",
    "compute_biometric_metrics",
    "resolve_quality_aware_thresholds",
    "DecisionResult",
    "decide_identification",
    "decide_verification",
    "UNKNOWN_PROMPT_EN",
]
