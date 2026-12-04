"""
tests/unit/test_live_and_drift.py
Tests for sliding-window majority voter, non-gated multi-speaker diarization
(Silero VAD + ECAPA + AgglomerativeClustering), and EMA drift adaptation.
"""
import json
import os
import subprocess
import numpy as np

from app.core.audio.decode import decode_audio_bytes, find_ffmpeg, normalize_loudness
from app.core.embedding.embedder import compute_centroid, extract_embedding
from app.core.embedding.template_manager import UserTemplate
from app.core.live.diarization import diarize_audio
from app.core.live.voting import SlidingWindowVoter


def test_sliding_window_voter_stops_flicker():
    voter = SlidingWindowVoter(history_size=5, min_votes=2)
    # Single noise spike shouldn't immediately lock
    o1 = voter.push("u1", "Rahul Sharma", "ACCEPT", 86.0)
    assert o1.decision != "ACCEPT"

    # Second vote confirms
    o2 = voter.push("u1", "Rahul Sharma", "ACCEPT", 90.0)
    assert o2.decision == "ACCEPT" and o2.speaker_id == "u1"

    # Brief 1-window noise drop doesn't wipe Rahul out
    o3 = voter.push(None, "Unknown Speaker", "UNKNOWN_SPEAKER", 30.0)
    assert o3.decision == "ACCEPT" and o3.speaker_id == "u1"


def test_two_speaker_diarization_without_gated_models():
    ffmpeg = find_ffmpeg()
    parts = {}
    texts = {
        "Daniel": "Hello team, today I completed the database migration and updated the authentication unit tests.",
        "Samantha": "Good evening everyone, today I reviewed the manager dashboard and tomorrow I will deploy the reports.",
    }
    for v, txt in texts.items():
        aiff = f"/tmp/diar_{v}.aiff"
        wav = f"/tmp/diar_{v}.wav"
        subprocess.run(["say", "-v", v, "-o", aiff, txt], check=True)
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", aiff, "-ac", "1", "-ar", "16000", wav], check=True)
        with open(wav, "rb") as f:
            pcm, _ = decode_audio_bytes(f.read(), filename=f"{v}.wav", target_sr=16000)
        parts[v] = normalize_loudness(pcm)
        for p in (aiff, wav):
            if os.path.exists(p):
                os.remove(p)

    # Templates
    emb_d = extract_embedding(parts["Daniel"], 16000).vector
    emb_s = extract_embedding(parts["Samantha"], 16000).vector
    templates = [
        UserTemplate("u_dan", "rahul", "Rahul Sharma", "employee", "Eng", emb_d, [emb_d]),
        UserTemplate("u_sam", "priya", "Priya Patel", "manager", "Mgmt", emb_s, [emb_s]),
    ]

    # Concatenate Daniel + 0.8s pause + Samantha
    pause = np.zeros(int(16000 * 0.8), dtype=np.float32)
    convo = np.concatenate([parts["Daniel"], pause, parts["Samantha"]]).astype(np.float32)

    segs = diarize_audio(convo, sr=16000, templates=templates, language_hint="en")
    assert len(segs) >= 2
    names = {s.speaker_name for s in segs}
    assert "Rahul Sharma" in names
    assert "Priya Patel" in names
    combined_en = " ".join(s.english_text.lower() for s in segs)
    assert "database" in combined_en or "dashboard" in combined_en


def test_real_time_live_summary_payload():
    from app.api.live import build_live_summary_payload

    p1 = build_live_summary_payload(["Hey, my name is Rahul Sharma and today I completed the login page."], speaker_name="Rahul Sharma")
    assert p1["type"] == "live_summary"
    assert len(p1["completed_work"]) >= 1
    assert len(p1["completed_work_details"]) >= 1
    assert all("my name" not in c.lower() for c in p1["completed_work"])

    p2 = build_live_summary_payload(
        [
            "Hey, my name is Rahul Sharma and today I completed the login page.",
            "API testing is pending and tomorrow tell Priya to deploy build high priority.",
        ],
        speaker_name="Rahul Sharma",
    )
    assert len(p2["pending_work"]) >= 1
    assert any(t["assignee"] == "Priya" and t["priority"] == "High" for t in p2["preview_tasks"])


def test_voter_and_diarization_reject_strangers():
    # Voter: 2 accepts outnumbered by 3 unknown frames MUST NOT lock onto a speaker
    voter = SlidingWindowVoter(history_size=5, min_votes=2)
    voter.push("u1", "Rahul Sharma", "ACCEPT", 85.0)
    voter.push(None, "Unknown Speaker", "UNKNOWN_SPEAKER", 20.0)
    voter.push(None, "Unknown Speaker", "UNKNOWN_SPEAKER", 25.0)
    voter.push("u1", "Rahul Sharma", "ACCEPT", 82.0)
    out = voter.push(None, "Unknown Speaker", "UNKNOWN_SPEAKER", 22.0)
    assert out.decision == "UNKNOWN_SPEAKER" and out.speaker_id is None

    # Diarization: stranger Karen MUST stay Unknown when only Daniel & Samantha are enrolled
    ffmpeg = find_ffmpeg()
    clips = {}
    for v, txt in [
        ("Daniel", "Today I completed the login API workflow cleanly."),
        ("Samantha", "Today I completed the frontend dashboard card cleanly."),
        ("Karen", "Good evening team, I am visiting today and reviewing QA testing notes carefully."),
    ]:
        aiff = f"/tmp/str_{v}.aiff"
        wav = f"/tmp/str_{v}.wav"
        subprocess.run(["say", "-v", v, "-o", aiff, txt], check=True)
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", aiff, "-ac", "1", "-ar", "16000", wav], check=True)
        with open(wav, "rb") as f:
            pcm, _ = decode_audio_bytes(f.read(), filename=f"{v}.wav", target_sr=16000)
        clips[v] = normalize_loudness(pcm)
        for p in (aiff, wav):
            if os.path.exists(p):
                os.remove(p)

    emb_d = extract_embedding(clips["Daniel"], 16000).vector
    emb_s = extract_embedding(clips["Samantha"], 16000).vector
    tpls = [
        UserTemplate("u_dan", "rahul", "Rahul Sharma", "employee", "Eng", emb_d, [emb_d]),
        UserTemplate("u_sam", "priya", "Priya Patel", "manager", "Mgmt", emb_s, [emb_s]),
    ]
    segs = diarize_audio(clips["Karen"], sr=16000, templates=tpls, language_hint="en")
    assert len(segs) >= 1
    assert all(not s.identified and "Unknown" in s.speaker_name for s in segs), segs


def test_instant_voter_turn_isolation_and_conversational_matcher():
    from app.api.live import _extract_latest_turn_audio
    from app.core.audio.quality import QualityReport
    from app.core.audio.vad import VADResult
    from app.core.matching.asnorm import apply_asnorm_to_candidates
    from app.core.matching.decision import decide_conversational_speaker
    from app.core.matching.scoring import score_all_templates

    # 1. Instant lock voter locks on the first high-conf frame, then HOLDS it: a rival has to win
    #    switch_confirm_windows in a row before the identity moves, so one stray frame can no
    #    longer flip the speaker mid-sentence.
    v = SlidingWindowVoter(history_size=4, min_votes=2, instant_conf_threshold=76.0,
                           switch_confirm_windows=2, switch_margin_pct=6.0)
    r1 = v.push("u1", "Harsh Marodia", "ACCEPT", 88.0)
    assert r1.decision == "ACCEPT" and r1.speaker_id == "u1" and r1.locked
    # One frame for a rival must NOT steal the turn
    r2 = v.push("u2", "Mohit Jain", "ACCEPT", 84.0)
    assert r2.decision == "ACCEPT" and r2.speaker_id == "u1", r2
    assert r2.challenger_streak == 1
    # A second consecutive confident frame for the rival does hand over (real hand-off)
    r3 = v.push("u2", "Mohit Jain", "ACCEPT", 86.0)
    assert r3.decision == "ACCEPT" and r3.speaker_id == "u2", r3
    # An explicit hand-off signal switches in a single window
    v2 = SlidingWindowVoter(history_size=4, min_votes=2, instant_conf_threshold=76.0)
    v2.push("u1", "Harsh Marodia", "ACCEPT", 90.0)
    r4 = v2.push("u2", "Mohit Jain", "ACCEPT", 79.0, handoff=True)
    assert r4.decision == "ACCEPT" and r4.speaker_id == "u2", r4

    # 2. _extract_latest_turn_audio isolates latest speaker turn after a >=0.45s gap
    sr = 16000
    audio = np.ones(sr * 3, dtype=np.float32) * 0.1
    vad = VADResult(
        segments=[{"start_sec": 0.1, "end_sec": 1.0}, {"start_sec": 1.7, "end_sec": 2.8}],
        speech_audio=audio,
        speech_seconds=2.0,
        total_seconds=3.0,
        speech_ratio=0.67,
        mask=np.ones(sr * 3, dtype=bool),
    )
    turn = _extract_latest_turn_audio(audio, vad, sr=sr)
    assert abs((len(turn) / sr) - 1.1) < 0.05

    # 3. Conversational matcher tolerates realistic noisy mic quality while rejecting stranger
    rng = np.random.default_rng(7)
    u1 = rng.standard_normal(192).astype(np.float32); u1 /= np.linalg.norm(u1)
    u2 = rng.standard_normal(192).astype(np.float32); u2 /= np.linalg.norm(u2)
    stranger = rng.standard_normal(192).astype(np.float32); stranger /= np.linalg.norm(stranger)
    # Add realistic intra-speaker variance in 192-D space (norm ~0.76 -> cosine ~0.79)
    probe_u1 = (u1 + 0.055 * rng.standard_normal(192)).astype(np.float32)
    probe_u1 /= np.linalg.norm(probe_u1)
    cohort = rng.standard_normal((30, 192)).astype(np.float32)
    cohort /= np.linalg.norm(cohort, axis=1, keepdims=True)
    tpls = [
        UserTemplate("u1", "harsh", "Harsh Marodia", "employee", "Eng", u1, [u1]),
        UserTemplate("u2", "mohit", "Mohit Jain", "employee", "Eng", u2, [u2]),
    ]
    mild_q = QualityReport(score=52.0, ok=False, reason_codes=["LOW_SNR"], speech_seconds=1.5, total_seconds=2.0, snr_db=6.8)
    dec_ok = decide_conversational_speaker(
        apply_asnorm_to_candidates(probe_u1, score_all_templates(probe_u1, tpls), cohort=cohort),
        quality=mild_q,
        spoof_risk=0.22,
    )
    assert dec_ok.identified and dec_ok.matched_user_id == "u1"

    dec_stranger = decide_conversational_speaker(
        apply_asnorm_to_candidates(stranger, score_all_templates(stranger, tpls), cohort=cohort),
        quality=mild_q,
    )
    assert not dec_stranger.identified and dec_stranger.decision == "UNKNOWN_SPEAKER"


def test_live_speaker_pipeline_continuity_handoff_and_stranger_isolation():
    from app.core.audio.quality import evaluate_quality
    from app.core.audio.vad import detect_speech
    from app.core.live.stream_tracker import LiveSpeakerPipeline
    from app.core.matching.decision import decide_conversational_speaker
    from app.core.matching.scoring import CandidateScore

    ffmpeg = find_ffmpeg()
    clips = {}
    for v, txt in [
        ("Daniel", "Hello team, today I completed the database migration and updated the authentication unit tests."),
        ("Samantha", "Good evening everyone, today I reviewed the frontend deployment and fixed all lint errors."),
        ("Karen", "Good evening team, I am visiting today and reviewing QA testing notes carefully."),
    ]:
        aiff = f"/tmp/pipe_{v}.aiff"
        wav = f"/tmp/pipe_{v}.wav"
        subprocess.run(["say", "-v", v, "-o", aiff, txt], check=True)
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", aiff, "-ac", "1", "-ar", "16000", wav], check=True)
        with open(wav, "rb") as f:
            pcm, _ = decode_audio_bytes(f.read(), filename=f"{v}.wav", target_sr=16000)
        clips[v] = normalize_loudness(pcm)
        for p in (aiff, wav):
            if os.path.exists(p):
                os.remove(p)

    emb_d = extract_embedding(clips["Daniel"], 16000).vector
    emb_s = extract_embedding(clips["Samantha"], 16000).vector
    tpls = [
        UserTemplate("u_dan", "daniel", "Daniel Speaker", "employee", "Eng", emb_d, [emb_d]),
        UserTemplate("u_sam", "samantha", "Samantha Speaker", "manager", "Mgmt", emb_s, [emb_s]),
    ]

    pipeline = LiveSpeakerPipeline()
    # 1. Rapid initial lock on short 0.9s slice of Daniel
    d_slice = clips["Daniel"][: int(0.95 * 16000)]
    q1 = evaluate_quality(d_slice, d_slice, np.ones(len(d_slice), dtype=bool), sr=16000, min_speech_seconds=0.60)
    m1 = pipeline.evaluate_window(d_slice, d_slice, 16000, tpls, q1, now_ts=10.0)
    assert m1.decision.identified and m1.decision.matched_user_id == "u_dan"

    # 2. Rapid no-pause handoff ([Daniel 0.95s] + [0.15s gap] + [Samantha 1.25s])
    mixed = np.concatenate([
        clips["Daniel"][: int(0.95 * 16000)],
        np.zeros(int(0.15 * 16000), dtype=np.float32),
        clips["Samantha"][: int(1.25 * 16000)],
    ]).astype(np.float32)
    q2 = evaluate_quality(mixed, mixed, np.ones(len(mixed), dtype=bool), sr=16000, min_speech_seconds=0.60)
    m2 = pipeline.evaluate_window(mixed, mixed, 16000, tpls, q2, now_ts=10.5)
    assert m2.handoff_detected is True
    assert m2.trim_ring_samples > 0
    assert m2.decision.identified and m2.decision.matched_user_id == "u_sam"

    # 3. Stranger Karen immediately after Samantha NEVER inherits continuity and stays Unknown
    k_slice = clips["Karen"][: int(1.5 * 16000)]
    q3 = evaluate_quality(k_slice, k_slice, np.ones(len(k_slice), dtype=bool), sr=16000, min_speech_seconds=0.60)
    m3 = pipeline.evaluate_window(k_slice, k_slice, 16000, tpls, q3, now_ts=11.0)
    assert not m3.decision.identified and m3.decision.decision == "UNKNOWN_SPEAKER"
    assert pipeline.active_speaker_id is None

    # 4. Peak-sample rescue catches single-take crisp match even if average sample_score is modest
    cand = CandidateScore(
        template=tpls[0],
        raw_score=0.55,
        centroid_score=0.55,
        sample_score=0.50,
        best_sample_score=0.66,
        asnorm_z=3.6,
        asnorm_applied=True,
        final_score=0.55,
    )
    peak_dec = decide_conversational_speaker([cand], probe_consistency=0.85)
    assert peak_dec.identified and peak_dec.matched_user_id == "u_dan"


def test_merge_speaker_turns_hints_and_live_per_speaker_summary():
    from types import SimpleNamespace
    from app.api.live import _apply_live_speaker_hints, _merge_speaker_turns, build_live_summary_payload

    merged = _merge_speaker_turns([
        "Completed the database migration today",
        "Completed the database migration today.",
        "Also starting API load tests tomorrow",
    ])
    assert merged == "Completed the database migration today. Also starting API load tests tomorrow."

    u_dan = SimpleNamespace(id="u_dan", full_name="Daniel Speaker")
    seg_identified = SimpleNamespace(
        start_sec=0.0, end_sec=2.0, identified=True, speaker_id="u_dan",
        speaker_name="Daniel Speaker", confidence_pct=88.0, low_confidence=False,
    )
    seg_unknown = SimpleNamespace(
        start_sec=2.2, end_sec=4.0, identified=False, speaker_id=None,
        speaker_name="Unknown Speaker 1", confidence_pct=41.0, low_confidence=True,
    )
    hints = json.dumps([
        {"speaker_id": "u_dan", "start_sec": 2.3, "end_sec": 3.9, "confidence_pct": 84.5}
    ])
    _apply_live_speaker_hints([seg_identified, seg_unknown], hints, {"u_dan": u_dan})
    assert seg_unknown.identified is True
    assert seg_unknown.speaker_id == "u_dan"
    assert seg_unknown.speaker_name == "Daniel Speaker"
    assert seg_unknown.confidence_pct >= 84.5

    payload = build_live_summary_payload(
        [
            "Completed the login refactor",
            "Deployed billing fixes today",
            "Tomorrow I will deploy staging",
        ],
        speaker_name="Multi-Speaker",
        speaker_turns={
            "u_dan": {
                "speaker_id": "u_dan",
                "speaker_name": "Daniel Speaker",
                "turns": ["Completed the login refactor", "Tomorrow I will deploy staging"],
            },
            "u_sam": {
                "speaker_id": "u_sam",
                "speaker_name": "Samantha Host",
                "turns": ["Deployed billing fixes today"],
            },
        },
    )
    assert len(payload["speaker_summaries"]) == 2
    by_spk = {s["speaker_name"]: s for s in payload["speaker_summaries"]}
    assert by_spk["Daniel Speaker"]["turn_count"] == 2
    assert "login refactor" in by_spk["Daniel Speaker"]["merged_transcript"]
    assert "deploy staging" in by_spk["Daniel Speaker"]["merged_transcript"]
    assert by_spk["Samantha Host"]["turn_count"] == 1




def test_sticky_lock_stops_speaker_flapping_without_hiding_strangers():
    """The live speaker name used to flip back and forth mid-sentence: one noisy window above the
    instant-lock bar wiped the vote history and handed the turn to somebody else. The lock now holds
    through noise, switches only on confirmed evidence, and still drops immediately for a stranger."""
    from app.core.live.voting import SlidingWindowVoter

    # 1. A single stray high-confidence frame for a rival does NOT steal the turn
    v = SlidingWindowVoter(history_size=6, min_votes=2, instant_conf_threshold=74.0,
                           switch_confirm_windows=2, switch_margin_pct=6.0,
                           unknown_release_windows=2)
    assert v.push("u1", "Harsh", "ACCEPT", 86.0).speaker_id == "u1"
    for conf in (88.0, 84.0, 90.0):
        assert v.push("u1", "Harsh", "ACCEPT", conf).speaker_id == "u1"
    # rival, unknown, rival again — alternating noise must never move the lock
    assert v.push("u2", "Mohit", "ACCEPT", 81.0).speaker_id == "u1"
    assert v.push(None, "Unknown Speaker", "UNKNOWN_SPEAKER", 30.0).speaker_id == "u1"
    assert v.push("u2", "Mohit", "ACCEPT", 79.0).speaker_id == "u1"
    assert v.push("u1", "Harsh", "ACCEPT", 87.0).speaker_id == "u1"

    # 2. A real hand-off (two consecutive confident windows for the rival) DOES switch
    assert v.push("u2", "Mohit", "ACCEPT", 88.0).speaker_id == "u1"   # 1st window: still Harsh
    out = v.push("u2", "Mohit", "ACCEPT", 90.0)                       # 2nd window: hands over
    assert out.speaker_id == "u2" and out.decision == "ACCEPT", out

    # 3. A stranger is NEVER captioned under the locked speaker's name
    v2 = SlidingWindowVoter(history_size=6, min_votes=2, instant_conf_threshold=74.0,
                            unknown_release_windows=4)
    assert v2.push("u1", "Harsh", "ACCEPT", 92.0).speaker_id == "u1"
    stranger = v2.push(None, "Unknown Speaker", "UNKNOWN_SPEAKER", 22.0, unknown_is_reliable=True)
    assert stranger.speaker_id is None and stranger.decision == "UNKNOWN_SPEAKER", stranger

    # 4. A brief quality dip is still tolerated (not reliable evidence of a different voice)
    v3 = SlidingWindowVoter(history_size=6, min_votes=2, instant_conf_threshold=74.0,
                            unknown_release_windows=3)
    assert v3.push("u1", "Harsh", "ACCEPT", 92.0).speaker_id == "u1"
    assert v3.push(None, "Unknown Speaker", "UNKNOWN_SPEAKER", 28.0).speaker_id == "u1"
    assert v3.push("u1", "Harsh", "ACCEPT", 90.0).speaker_id == "u1"

    # 5. Silence clears the lock outright
    v3.reset()
    assert v3.locked_key is None
