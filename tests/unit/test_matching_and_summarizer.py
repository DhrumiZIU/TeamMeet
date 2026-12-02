"""
tests/unit/test_matching_and_summarizer.py
Unit tests for scoring, AS-Norm, biometric metrics (FAR/FRR/EER/minDCF),
decision engine, English work summarization, and spoken name matching.
"""
import numpy as np

from app.core.audio.quality import QualityReport
from app.core.embedding.embedder import check_sample_consistency, compute_centroid, l2_normalize
from app.core.embedding.template_manager import UserTemplate
from app.core.matching.asnorm import apply_asnorm_to_candidates
from app.core.matching.calibration import compute_biometric_metrics, resolve_quality_aware_thresholds
from app.core.matching.decision import UNKNOWN_PROMPT_EN, decide_identification, decide_verification
from app.core.matching.scoring import score_all_templates
from app.services.whisper_service import clean_mixed_english_terms
from app.services.work_summarizer import (
    extract_spoken_name_candidate,
    match_user_by_spoken_name,
    summarize_work_update,
)


def _unit_vec(seed: int, dim: int = 192) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return l2_normalize(rng.standard_normal(dim).astype(np.float32))


def test_consistency_and_centroid():
    base = _unit_vec(1)
    same = l2_normalize(base + 0.08 * _unit_vec(2))
    different = _unit_vec(99)

    ok_same, sim_same = check_sample_consistency(same, [base], threshold=0.40)
    ok_diff, sim_diff = check_sample_consistency(different, [base], threshold=0.40)
    assert ok_same and sim_same > 0.7
    assert not ok_diff and sim_diff < 0.3

    cent = compute_centroid([base, same])
    assert abs(float(np.linalg.norm(cent)) - 1.0) < 1e-5


def test_scoring_asnorm_and_decisions():
    u1_vec = _unit_vec(10)
    u2_vec = _unit_vec(20)
    t1 = UserTemplate("u1", "rahul", "Rahul Sharma", "employee", "Eng", u1_vec, [u1_vec])
    t2 = UserTemplate("u2", "priya", "Priya Patel", "employee", "Eng", u2_vec, [u2_vec])

    cohort = np.stack([_unit_vec(100 + i) for i in range(40)], axis=0)
    probe_u1 = l2_normalize(u1_vec + 0.05 * _unit_vec(11))
    probe_unknown = _unit_vec(555)

    good_q = QualityReport(score=88.0, ok=True, speech_seconds=6.5, total_seconds=7.0, snr_db=22.0)

    cands1 = apply_asnorm_to_candidates(probe_u1, score_all_templates(probe_u1, [t1, t2]), cohort=cohort)
    dec1 = decide_identification(cands1, good_q)
    assert dec1.decision == "ACCEPT"
    assert dec1.identified
    assert dec1.matched_user_id == "u1"
    assert "MATCH_CONFIRMED" in dec1.reason_codes

    cands_unk = apply_asnorm_to_candidates(probe_unknown, score_all_templates(probe_unknown, [t1, t2]), cohort=cohort)
    dec_unk = decide_identification(cands_unk, good_q)
    assert dec_unk.decision in ("UNKNOWN_SPEAKER", "STEP_UP")
    assert not dec_unk.identified
    assert dec_unk.spoken_prompt == UNKNOWN_PROMPT_EN

    # Audio too short (< 3s)
    short_q = QualityReport(score=30.0, ok=False, reason_codes=["TOO_SHORT_SPEECH"], speech_seconds=1.5)
    dec_short = decide_identification(cands1, short_q)
    assert dec_short.decision == "REJECT"
    assert "AUDIO_TOO_SHORT" in dec_short.reason_codes


def test_quality_aware_band_widening():
    hi_th = resolve_quality_aware_thresholds(None, quality_score=90.0)
    lo_th = resolve_quality_aware_thresholds(None, quality_score=45.0)
    assert not hi_th["quality_widened"]
    assert lo_th["quality_widened"]
    assert lo_th["accept_threshold"] > hi_th["accept_threshold"]
    assert lo_th["step_up_threshold"] < hi_th["step_up_threshold"]


def test_biometric_metrics_far_frr_eer_mindcf():
    genuine = [0.72, 0.78, 0.81, 0.69, 0.85, 0.75]
    impostor = [0.12, 0.25, 0.31, 0.18, 0.22, 0.05]
    m = compute_biometric_metrics(genuine, impostor)
    assert m.eer == 0.0
    assert m.min_dcf == 0.0
    assert 0.31 < m.threshold_at_target_far < 0.70


def test_verify_outcome():
    u1_vec = _unit_vec(10)
    t1 = UserTemplate("u1", "rahul", "Rahul Sharma", "employee", "Eng", u1_vec, [u1_vec])
    good_q = QualityReport(score=85.0, ok=True, speech_seconds=5.0)
    probe = l2_normalize(u1_vec + 0.04 * _unit_vec(12))
    cands = score_all_templates(probe, [t1])
    dec = decide_verification(cands[0], good_q)
    assert dec.decision == "ACCEPT" and dec.identified


def test_english_summary_mixed_cleanup_and_task_extraction():
    raw = "Namaste, aaj maine login page complete kiya, but API integration baaki hai. Kal deployment karunga."
    cleaned = clean_mixed_english_terms(raw)
    assert "namaste" not in cleaned.lower()
    assert "today" in cleaned.lower()
    assert "tomorrow" in cleaned.lower()

    summary = summarize_work_update(
        "Today I completed the login UI screen. The payment gateway API integration is pending due to an urgent blocker. Tomorrow I will finish unit testing.",
        speaker_name="Rahul Sharma",
    )
    assert len(summary.completed_work) >= 1
    assert len(summary.pending_work) >= 1
    assert len(summary.tomorrow_plan) >= 1
    assert len(summary.blockers) >= 1
    assert "Rahul Sharma" in summary.english_summary
    statuses = {t.status for t in summary.tasks}
    assert "Completed" in statuses
    assert "Pending" in statuses
    assert any(t.priority == "High" for t in summary.tasks)


def test_spoken_name_extraction_and_matching():
    class FakeUser:
        def __init__(self, uid, username, full_name):
            self.id = uid; self.username = username; self.full_name = full_name

    users = [FakeUser("1", "rahul", "Rahul Sharma"), FakeUser("2", "priya", "Priya Patel")]
    name, rem = extract_spoken_name_candidate("My name is Rahul and today I finished the dashboard fix.")
    assert name == "Rahul"
    assert "dashboard fix" in rem
    matched = match_user_by_spoken_name(name, users)
    assert matched is not None and matched.id == "1"

    name2, _ = extract_spoken_name_candidate("My name is Priya Patel.")
    assert name2 == "Priya Patel"
    matched2 = match_user_by_spoken_name(name2, users)
    assert matched2 is not None and matched2.id == "2"


def test_compound_completed_pending_tomorrow_anaphora():
    samples = [
        "I have completed my teammate's work and my QA testing work is remaining and I will do it tomorrow.",
        "I completed my teammate's work and my QA testing is pending and I will do it tomorrow.",
        "I finished my teammate work, my QA testing work is left, I will do it tomorrow.",
    ]
    for text in samples:
        res = summarize_work_update(text, speaker_name="Harsh")
        assert len(res.completed_work) >= 1, f"Missing completed for: {text}"
        assert len(res.pending_work) >= 1, f"Missing pending for: {text}"
        assert len(res.tomorrow_plan) >= 1, f"Missing tomorrow for: {text}"
        assert all("do it" not in t.lower() for t in res.tomorrow_plan), f"Bogus 'Do it' in tomorrow_plan: {res.tomorrow_plan}"
        statuses = {t.status for t in res.tasks}
        assert "Completed" in statuses
        assert "Pending" in statuses
        assert any(t.status == "Pending" and t.deadline_days == 1 for t in res.tasks)


def test_advanced_voice_command_assignment():
    res = summarize_work_update(
        "Assign task fix payment API to Rahul, high priority, project Backend, due tomorrow",
        speaker_name="Manager",
    )
    assert len(res.voice_commands_detected) == 1
    cmd_task = res.tasks[0]
    assert cmd_task.priority == "High"
    assert cmd_task.deadline_days == 1
    assert cmd_task.project == "Backend"
    assert cmd_task.assignee_name == "Rahul"


def test_alexa_style_conversational_delegation_and_summary():
    res1 = summarize_work_update(
        "Hey TaskMeet, tell Rahul to fix login bug and session timeout by tomorrow high priority",
        speaker_name="Priya Patel",
    )
    assert len(res1.voice_commands_detected) == 1
    t1 = res1.tasks[0]
    assert t1.assignee_name == "Rahul"
    assert t1.priority == "High"
    assert t1.deadline_days == 1
    assert "Fix login bug and session timeout" in t1.title
    assert "Assigned tasks: Rahul:" in res1.english_summary

    res2 = summarize_work_update(
        "Okay team, Priya needs to review API docs project Backend asap.",
        speaker_name="Manager",
    )
    assert len(res2.voice_commands_detected) == 1
    t2 = res2.tasks[0]
    assert t2.assignee_name == "Priya"
    assert t2.priority == "High"
    assert t2.project == "Backend"
    assert "Review API docs" in t2.title


def test_free_timing_guardrails_and_summary_details():
    from app.services.work_summarizer import apply_timing_guardrail, extract_spoken_minutes

    assert apply_timing_guardrail(-50) == 90.0
    assert apply_timing_guardrail(5) == 15.0
    assert apply_timing_guardrail(9999) == 480.0
    assert apply_timing_guardrail("bad") == 90.0
    assert apply_timing_guardrail(47) == 45.0
    assert extract_spoken_minutes("Finished login fix, took 2 hours") == 120.0
    assert extract_spoken_minutes("QA took 45 mins") == 45.0

    res = summarize_work_update(
        "Completed auth bug fix, took 1.5 hours. Dashboard styling is pending. Tomorrow I will deploy API update.",
        speaker_name="Harsh",
    )
    assert len(res.completed_work_details) >= 1
    cd = res.completed_work_details[0]
    assert cd["completed_at"] and cd["completed_label"]
    assert cd["expected_label"] and cd["actual_label"] == "1h 30m"
    assert len(res.pending_work_details) >= 1
    assert res.pending_work_details[0]["expected_label"]
    assert len(res.tomorrow_plan_details) >= 1
    assert "Tomorrow" in res.tomorrow_plan_details[0]["target_label"]


def test_greetings_and_self_intros_not_extracted_as_tasks():
    # Pure greeting / intro -> zero tasks created!
    for phrase in (
        "Hey, my name is Harsh Marodia",
        "Hi hello hey my name is Rahul Sharma",
        "Hello everyone, good morning team, I am Priya speaking",
        "Thank you, nothing else today",
    ):
        r_empty = summarize_work_update(phrase, speaker_name="Harsh")
        assert r_empty.tasks == [], f"Unexpected task for chatter: {phrase} -> {r_empty.tasks}"
        assert r_empty.pending_work == []

    # Greeting + intro + real task -> intro removed, real task preserved!
    r_mixed = summarize_work_update(
        "Hey, my name is Rahul Sharma and today I completed login screen and API testing is pending.",
        speaker_name="Rahul Sharma",
    )
    titles_low = [t.title.lower() for t in r_mixed.tasks]
    assert all("my name" not in t and "rahul" not in t and "hey" not in t for t in titles_low), titles_low
    assert any("login screen" in t for t in titles_low), titles_low
    assert any("api testing" in t for t in titles_low), titles_low

    # Intro followed by Alexa delegation -> intro stripped, delegation assigned cleanly!
    r_del = summarize_work_update(
        "Hello, I am Priya. Tell Amit to fix checkout bug by tomorrow high priority.",
        speaker_name="Priya",
    )
    assert len(r_del.tasks) == 1
    assert r_del.tasks[0].assignee_name == "Amit"
    assert "Fix checkout bug" in r_del.tasks[0].title


def test_strict_accuracy_gates_block_random_and_mixed_voices():
    from app.core.matching.scoring import CandidateScore

    u1_vec = _unit_vec(71)
    t1 = UserTemplate("u1", "rahul", "Rahul Sharma", "employee", "Eng", u1_vec, [u1_vec])
    good_q = QualityReport(score=90.0, ok=True, speech_seconds=5.0, total_seconds=5.0, snr_db=22.0)

    # 1. Single enrolled user MUST NOT blindly accept a weak 0.62 match
    weak = CandidateScore(template=t1, raw_score=0.58, centroid_score=0.58, sample_score=0.58, best_sample_score=0.58, final_score=0.62)
    dec_single = decide_identification([weak], good_q)
    assert dec_single.decision != "ACCEPT" and not dec_single.identified

    # 2. Mixed 2-speaker probe (split consistency 0.15) MUST NOT accept even with higher score
    strong = CandidateScore(template=t1, raw_score=0.80, centroid_score=0.80, sample_score=0.80, best_sample_score=0.80, final_score=0.80)
    dec_mixed = decide_identification([strong], good_q, probe_consistency=0.15)
    assert dec_mixed.decision != "ACCEPT" and not dec_mixed.identified
    assert "MIXED_OR_UNSTABLE_SPEECH" in dec_mixed.reason_codes

    # 3. Weak impostor cannot be inflated by AS-Norm above raw cosine score
    cohort = np.stack([_unit_vec(200 + i) for i in range(25)], axis=0)
    imp_probe = l2_normalize(0.35 * u1_vec + np.sqrt(max(0.0, 1.0 - 0.35 ** 2)) * _unit_vec(300))
    cands_imp = apply_asnorm_to_candidates(imp_probe, score_all_templates(imp_probe, [t1]), cohort=cohort)
    assert cands_imp[0].final_score <= cands_imp[0].raw_score + 1e-6
    assert decide_identification(cands_imp, good_q).decision == "UNKNOWN_SPEAKER"
