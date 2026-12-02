"""
app/core/matching/decision.py
Risk-based decision engine for 1:N speaker identification and 1:1 verification.
Always emits full explainability reason codes AND polite conversational prompt
when speaker is not detected.
"""
from dataclasses import dataclass, field
from typing import List, Optional

from app.config.settings import get_config, get_strings
from app.core.audio.quality import QualityReport
from app.core.matching.calibration import resolve_quality_aware_thresholds
from app.core.matching.scoring import CandidateScore


UNKNOWN_PROMPT_EN = (
    "Sorry for disturbing, I am not able to detect who is speaking. "
    "Please tell me your name first, then speak your work update."
)


@dataclass
class DecisionResult:
    decision: str                    # ACCEPT | STEP_UP | REJECT | UNKNOWN_SPEAKER
    identified: bool
    matched_user_id: Optional[str] = None
    matched_username: Optional[str] = None
    matched_full_name: Optional[str] = None
    confidence_pct: float = 0.0
    final_score: float = 0.0
    raw_score: float = 0.0
    asnorm_z: float = 0.0
    second_best_score: float = 0.0
    margin: float = 0.0
    threshold_used: float = 0.0
    step_up_threshold_used: float = 0.0
    quality_score: float = 0.0
    liveness_ok: bool = True
    spoof_risk: float = 0.0
    reason_codes: List[str] = field(default_factory=list)
    message: str = ""
    spoken_prompt: Optional[str] = None


def _score_to_confidence_pct(score: float, threshold: float) -> float:
    """Convert raw/blended score relative to threshold into intuitive 0–100% display value."""
    # Map threshold -> 75%, threshold+0.25 -> 99%, below threshold scales down smoothly
    pct = 75.0 + (score - threshold) * 96.0
    return round(float(max(0.0, min(99.9, pct))), 1)


def decide_identification(
    candidates: List[CandidateScore],
    quality: QualityReport,
    device_key: Optional[str] = None,
    liveness_ok: bool = True,
    spoof_risk: float = 0.0,
    lang: str = "en",
    probe_consistency: float = 1.0,
    min_speech_seconds_override: Optional[float] = None,
) -> DecisionResult:
    """
    1:N speaker identification decision:
    Accept only if final_score >= threshold AND raw cosine >= raw_floor
    AND enrolled sample consensus >= sample_floor AND split-segment consistency OK
    AND margin vs second-best >= min_margin AND quality OK AND spoof_risk low.
    """
    m_cfg = get_config()["matching"]
    a_cfg = get_config()["antispoof"]
    strings = get_strings(lang)

    min_sec = float(min_speech_seconds_override if min_speech_seconds_override is not None else m_cfg.get("min_speech_seconds_for_identify", 3.0))
    if quality.speech_seconds < min_sec or "SILENCE_ONLY" in quality.reason_codes:
        return DecisionResult(
            decision="REJECT",
            identified=False,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=list(set(quality.reason_codes + ["AUDIO_TOO_SHORT"])),
            message=strings.get("audio_too_short", "Audio too short — please speak for at least 3 seconds."),
        )

    th = resolve_quality_aware_thresholds(device_key, quality.score)
    accept_th = th["accept_threshold"]
    step_th = th["step_up_threshold"]
    min_margin = th["min_margin"]
    raw_floor = float(m_cfg.get("raw_score_floor", 0.56))
    sample_floor = float(m_cfg.get("min_sample_consensus_score", 0.52))
    min_split = float(m_cfg.get("min_probe_split_consistency", 0.38))
    single_user_floor = float(m_cfg.get("single_user_safety_floor", 0.68))

    if not candidates:
        return DecisionResult(
            decision="UNKNOWN_SPEAKER",
            identified=False,
            threshold_used=accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=["NO_ENROLLED_USERS"],
            message="No enrolled voice profiles exist yet.",
            spoken_prompt=strings.get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN),
        )

    best = candidates[0]
    second_score = candidates[1].final_score if len(candidates) > 1 else -1.0
    margin = round(best.final_score - second_score, 4) if len(candidates) > 1 else 1.0
    effective_accept_th = max(accept_th, single_user_floor) if len(candidates) == 1 else accept_th
    conf_pct = _score_to_confidence_pct(best.final_score, effective_accept_th)

    reasons: List[str] = []
    if th["quality_widened"]:
        reasons.append("QUALITY_UNCERTAIN_BAND")
    if not quality.ok:
        reasons.extend(quality.reason_codes)

    high_spoof = float(a_cfg.get("high_risk_threshold", 0.7))
    low_spoof = float(a_cfg.get("low_risk_threshold", 0.3))
    if spoof_risk >= high_spoof:
        reasons.append("HIGH_SPOOF_RISK")
        return DecisionResult(
            decision="REJECT",
            identified=False,
            matched_user_id=best.template.user_id,
            matched_username=best.template.username,
            matched_full_name=best.template.full_name,
            confidence_pct=conf_pct,
            final_score=best.final_score,
            raw_score=best.raw_score,
            asnorm_z=best.asnorm_z,
            second_best_score=second_score if len(candidates) > 1 else 0.0,
            margin=margin,
            threshold_used=effective_accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=reasons,
            message="Verification rejected due to high spoof risk.",
        )

    if not liveness_ok:
        reasons.append("LIVENESS_FAILED")
        return DecisionResult(
            decision="REJECT",
            identified=False,
            confidence_pct=conf_pct,
            final_score=best.final_score,
            raw_score=best.raw_score,
            threshold_used=effective_accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=False,
            spoof_risk=spoof_risk,
            reason_codes=reasons,
            message="Liveness challenge check failed.",
        )

    margin_ok = (len(candidates) == 1) or (margin >= min_margin)
    raw_ok = best.raw_score >= (max(raw_floor, 0.60) if len(candidates) == 1 else raw_floor)
    sample_ok = best.sample_score >= sample_floor
    split_ok = probe_consistency >= min_split

    if not raw_ok:
        reasons.append("RAW_SCORE_BELOW_FLOOR")
    if not sample_ok:
        reasons.append("LOW_SAMPLE_CONSENSUS")
    if not split_ok:
        reasons.append("MIXED_OR_UNSTABLE_SPEECH")

    # Strict ACCEPT requires all biometric + quality + spoof + consistency gates
    if (
        best.final_score >= effective_accept_th
        and margin_ok
        and raw_ok
        and sample_ok
        and split_ok
        and quality.ok
        and spoof_risk < low_spoof
    ):
        reasons.append("MATCH_CONFIRMED")
        return DecisionResult(
            decision="ACCEPT",
            identified=True,
            matched_user_id=best.template.user_id,
            matched_username=best.template.username,
            matched_full_name=best.template.full_name,
            confidence_pct=conf_pct,
            final_score=best.final_score,
            raw_score=best.raw_score,
            asnorm_z=best.asnorm_z,
            second_best_score=second_score if len(candidates) > 1 else 0.0,
            margin=margin,
            threshold_used=effective_accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=True,
            spoof_risk=spoof_risk,
            reason_codes=reasons,
            message=f"Speaker identified as {best.template.full_name}.",
        )

    # Borderline zone ONLY if above step_th AND near raw_floor (prevents clear strangers triggering STEP_UP)
    if best.final_score >= step_th and best.raw_score >= (raw_floor - 0.08):
        if not margin_ok:
            reasons.append("LOW_MARGIN_AMBIGUOUS")
        elif best.final_score < effective_accept_th:
            reasons.append("BORDERLINE_SCORE")
        if spoof_risk >= low_spoof:
            reasons.append("MEDIUM_SPOOF_RISK")
        return DecisionResult(
            decision="STEP_UP",
            identified=False,
            matched_user_id=best.template.user_id,
            matched_username=best.template.username,
            matched_full_name=best.template.full_name,
            confidence_pct=conf_pct,
            final_score=best.final_score,
            raw_score=best.raw_score,
            asnorm_z=best.asnorm_z,
            second_best_score=second_score if len(candidates) > 1 else 0.0,
            margin=margin,
            threshold_used=effective_accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=reasons,
            message="Uncertain voice match — please confirm your identity (name / step-up verification).",
            spoken_prompt=strings.get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN),
        )

    reasons.append("SCORE_BELOW_THRESHOLD")
    return DecisionResult(
        decision="UNKNOWN_SPEAKER",
        identified=False,
        confidence_pct=conf_pct,
        final_score=best.final_score,
        raw_score=best.raw_score,
        asnorm_z=best.asnorm_z,
        second_best_score=second_score if len(candidates) > 1 else 0.0,
        margin=margin,
        threshold_used=effective_accept_th,
        step_up_threshold_used=step_th,
        quality_score=quality.score,
        liveness_ok=liveness_ok,
        spoof_risk=spoof_risk,
        reason_codes=reasons,
        message=strings.get("unknown_speaker", "Unknown Speaker"),
        spoken_prompt=strings.get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN),
    )


def decide_verification(
    claimed_candidate: Optional[CandidateScore],
    quality: QualityReport,
    device_key: Optional[str] = None,
    liveness_ok: bool = True,
    spoof_risk: float = 0.0,
    lang: str = "en",
    probe_consistency: float = 1.0,
) -> DecisionResult:
    """1:1 verification decision against claimed speaker X."""
    m_cfg = get_config()["matching"]
    a_cfg = get_config()["antispoof"]
    strings = get_strings(lang)

    min_sec = float(m_cfg.get("min_speech_seconds_for_identify", 3.0))
    if quality.speech_seconds < min_sec or "SILENCE_ONLY" in quality.reason_codes:
        return DecisionResult(
            decision="REJECT",
            identified=False,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=list(set(quality.reason_codes + ["AUDIO_TOO_SHORT"])),
            message=strings.get("audio_too_short", "Audio too short — please speak for at least 3 seconds."),
        )

    if claimed_candidate is None:
        return DecisionResult(
            decision="REJECT",
            identified=False,
            quality_score=quality.score,
            reason_codes=["NO_VOICE_TEMPLATE"],
            message="User has no enrolled voice template.",
        )

    th = resolve_quality_aware_thresholds(device_key, quality.score)
    accept_th = max(th["accept_threshold"], float(m_cfg.get("single_user_safety_floor", 0.68)))
    step_th = th["step_up_threshold"]
    raw_floor = float(m_cfg.get("raw_score_floor", 0.56))
    sample_floor = float(m_cfg.get("min_sample_consensus_score", 0.52))
    min_split = float(m_cfg.get("min_probe_split_consistency", 0.38))
    conf_pct = _score_to_confidence_pct(claimed_candidate.final_score, accept_th)

    reasons: List[str] = []
    if not quality.ok:
        reasons.extend(quality.reason_codes)

    high_spoof = float(a_cfg.get("high_risk_threshold", 0.7))
    low_spoof = float(a_cfg.get("low_risk_threshold", 0.3))
    if not liveness_ok or spoof_risk >= high_spoof:
        if spoof_risk >= high_spoof:
            reasons.append("HIGH_SPOOF_RISK")
        if not liveness_ok:
            reasons.append("LIVENESS_FAILED")
        return DecisionResult(
            decision="REJECT",
            identified=False,
            matched_user_id=claimed_candidate.template.user_id,
            matched_username=claimed_candidate.template.username,
            matched_full_name=claimed_candidate.template.full_name,
            confidence_pct=conf_pct,
            final_score=claimed_candidate.final_score,
            raw_score=claimed_candidate.raw_score,
            asnorm_z=claimed_candidate.asnorm_z,
            threshold_used=accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=reasons,
            message="Verification failed security check.",
        )

    raw_ok = claimed_candidate.raw_score >= raw_floor
    sample_ok = claimed_candidate.sample_score >= sample_floor
    split_ok = probe_consistency >= min_split
    if not raw_ok:
        reasons.append("RAW_SCORE_BELOW_FLOOR")
    if not sample_ok:
        reasons.append("LOW_SAMPLE_CONSENSUS")
    if not split_ok:
        reasons.append("MIXED_OR_UNSTABLE_SPEECH")

    if (
        claimed_candidate.final_score >= accept_th
        and raw_ok
        and sample_ok
        and split_ok
        and quality.ok
        and spoof_risk < low_spoof
    ):
        reasons.append("VERIFY_ACCEPTED")
        return DecisionResult(
            decision="ACCEPT",
            identified=True,
            matched_user_id=claimed_candidate.template.user_id,
            matched_username=claimed_candidate.template.username,
            matched_full_name=claimed_candidate.template.full_name,
            confidence_pct=conf_pct,
            final_score=claimed_candidate.final_score,
            raw_score=claimed_candidate.raw_score,
            asnorm_z=claimed_candidate.asnorm_z,
            threshold_used=accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=reasons,
            message=f"Identity verified for {claimed_candidate.template.full_name}.",
        )

    if claimed_candidate.final_score >= step_th and claimed_candidate.raw_score >= (raw_floor - 0.08):
        reasons.append("BORDERLINE_VERIFY_STEP_UP")
        return DecisionResult(
            decision="STEP_UP",
            identified=False,
            matched_user_id=claimed_candidate.template.user_id,
            matched_username=claimed_candidate.template.username,
            matched_full_name=claimed_candidate.template.full_name,
            confidence_pct=conf_pct,
            final_score=claimed_candidate.final_score,
            raw_score=claimed_candidate.raw_score,
            asnorm_z=claimed_candidate.asnorm_z,
            threshold_used=accept_th,
            step_up_threshold_used=step_th,
            quality_score=quality.score,
            liveness_ok=liveness_ok,
            spoof_risk=spoof_risk,
            reason_codes=reasons,
            message="Voice match uncertain — complete PIN/TOTP step-up verification.",
        )

    reasons.append("SCORE_BELOW_THRESHOLD")
    return DecisionResult(
        decision="REJECT",
        identified=False,
        matched_user_id=claimed_candidate.template.user_id,
        matched_username=claimed_candidate.template.username,
        matched_full_name=claimed_candidate.template.full_name,
        confidence_pct=conf_pct,
        final_score=claimed_candidate.final_score,
        raw_score=claimed_candidate.raw_score,
        asnorm_z=claimed_candidate.asnorm_z,
        threshold_used=accept_th,
        step_up_threshold_used=step_th,
        quality_score=quality.score,
        liveness_ok=liveness_ok,
        spoof_risk=spoof_risk,
        reason_codes=reasons,
        message="Voice did not match the claimed user.",
    )


def decide_conversational_speaker(
    candidates: List[CandidateScore],
    quality: Optional[QualityReport] = None,
    device_key: Optional[str] = None,
    spoof_risk: float = 0.0,
    probe_consistency: float = 1.0,
    lang: str = "en",
) -> DecisionResult:
    """
    Fast, responsive 1:N speaker matching for live stand-ups, diarization turns,
    and voice work updates. Tolerates real laptop/headset acoustics while still
    blocking un-enrolled strangers cleanly via sample consensus + margin + AS-Norm Z.
    """
    m_cfg = get_config()["matching"]
    a_cfg = get_config()["antispoof"]
    strings = get_strings(lang)

    q_score = quality.score if quality else 80.0
    if quality and ("SILENCE_ONLY" in quality.reason_codes or quality.suspicious_codec):
        return DecisionResult(
            decision="UNKNOWN_SPEAKER",
            identified=False,
            quality_score=q_score,
            spoof_risk=spoof_risk,
            reason_codes=list(quality.reason_codes),
            message="No clear human speech detected.",
            spoken_prompt=strings.get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN),
        )

    th = resolve_quality_aware_thresholds(device_key, max(q_score, 70.0))
    conv_accept = max(0.52, float(th["accept_threshold"]) - 0.12)
    single_floor = max(0.56, float(m_cfg.get("single_user_safety_floor", 0.68)) - 0.10)
    min_margin = min(0.04, float(th["min_margin"]))
    high_spoof = float(a_cfg.get("high_risk_threshold", 0.72))

    if not candidates:
        return DecisionResult(
            decision="UNKNOWN_SPEAKER",
            identified=False,
            threshold_used=conv_accept,
            quality_score=q_score,
            spoof_risk=spoof_risk,
            reason_codes=["NO_ENROLLED_USERS"],
            message="No enrolled voice profiles exist yet.",
            spoken_prompt=strings.get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN),
        )

    best = candidates[0]
    second_score = candidates[1].final_score if len(candidates) > 1 else -1.0
    margin = round(best.final_score - second_score, 4) if len(candidates) > 1 else 1.0
    eff_th = max(conv_accept, single_floor) if len(candidates) == 1 else conv_accept
    conf_pct = _score_to_confidence_pct(best.final_score, eff_th)

    if spoof_risk >= high_spoof:
        return DecisionResult(
            decision="UNKNOWN_SPEAKER",
            identified=False,
            matched_user_id=best.template.user_id,
            matched_username=best.template.username,
            matched_full_name=best.template.full_name,
            confidence_pct=conf_pct,
            final_score=best.final_score,
            raw_score=best.raw_score,
            asnorm_z=best.asnorm_z,
            second_best_score=second_score if len(candidates) > 1 else 0.0,
            margin=margin,
            threshold_used=eff_th,
            quality_score=q_score,
            spoof_risk=spoof_risk,
            reason_codes=["HIGH_SPOOF_RISK"],
            message="Verification rejected due to high spoof risk.",
        )

    margin_ok = (len(candidates) == 1) or (margin >= min_margin)
    best_sample = float(getattr(best, "best_sample_score", best.sample_score) or best.sample_score)
    split_ok = probe_consistency >= 0.25

    standard_hit = (
        best.final_score >= eff_th
        and best_sample >= 0.48
        and best.raw_score >= 0.42
        and margin_ok
        and split_ok
    )
    # Z-score rescue: handles real-mic channel shift & cross-lingual takes far above cohort impostors
    z_rescue = (
        best.asnorm_applied
        and best.asnorm_z >= 3.2
        and best_sample >= 0.46
        and best.raw_score >= 0.40
        and (len(candidates) == 1 or margin >= 0.08)
        and split_ok
    )

    # Peak-sample rescue for crisp <1.5s live bursts matching an enrolled take cleanly
    peak_rescue = (
        best_sample >= 0.56
        and best.raw_score >= 0.44
        and (len(candidates) == 1 or margin >= 0.04)
        and (not best.asnorm_applied or best.asnorm_z >= 2.8)
        and split_ok
    )

    # Close-team tiebreak: when two enrolled teammates score high & close, pick leading candidate instead of Unknown
    close_team_best = (
        len(candidates) > 1
        and best.final_score >= 0.58
        and best.raw_score >= 0.45
        and best_sample >= 0.52
        and (not best.asnorm_applied or best.asnorm_z >= 4.0)
        and split_ok
    )

    if standard_hit or z_rescue or peak_rescue or close_team_best:
        # Floor accepted conversational display confidence sensibly at 74%+
        display_conf = max(conf_pct, round(float(min(99.5, 74.0 + max(0.0, best_sample - 0.50) * 65.0)), 1))
        reason_tag = (
            "MATCH_CONFIRMED"
            if standard_hit
            else ("Z_SCORE_MATCH_CONFIRMED" if z_rescue else ("PEAK_SAMPLE_CONFIRMED" if peak_rescue else "TEAM_CLOSEST_MATCH"))
        )
        return DecisionResult(
            decision="ACCEPT",
            identified=True,
            matched_user_id=best.template.user_id,
            matched_username=best.template.username,
            matched_full_name=best.template.full_name,
            confidence_pct=display_conf,
            final_score=best.final_score,
            raw_score=best.raw_score,
            asnorm_z=best.asnorm_z,
            second_best_score=second_score if len(candidates) > 1 else 0.0,
            margin=margin,
            threshold_used=eff_th,
            quality_score=q_score,
            liveness_ok=True,
            spoof_risk=spoof_risk,
            reason_codes=[reason_tag],
            message=f"Speaker identified as {best.template.full_name}.",
        )

    return DecisionResult(
        decision="UNKNOWN_SPEAKER",
        identified=False,
        matched_user_id=best.template.user_id,
        matched_username=best.template.username,
        matched_full_name=best.template.full_name,
        confidence_pct=conf_pct,
        final_score=best.final_score,
        raw_score=best.raw_score,
        asnorm_z=best.asnorm_z,
        second_best_score=second_score if len(candidates) > 1 else 0.0,
        margin=margin,
        threshold_used=eff_th,
        quality_score=q_score,
        spoof_risk=spoof_risk,
        reason_codes=["CONVERSATIONAL_NO_MATCH"],
        message="Unknown speaker detected.",
        spoken_prompt=strings.get("unknown_speaker_prompt", UNKNOWN_PROMPT_EN),
    )
