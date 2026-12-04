"""
app/core/live/stream_tracker.py
Advanced online live speaker identification engine for real-time WebSocket stand-ups:
  - Fast turn boundary extraction (isolated post-pause speech without cross-speaker bleed)
  - SNR-aware light stationary denoising (removes fan/AC hum only on noisy mics without blurring vocal formants)
  - Acoustic change-point detection (detects rapid mid-buffer speaker handoffs with near-zero pauses & prunes stale audio)
  - Multi-scale embedding fusion (turn + trailing-window fusion when temporally coherent)
  - Transient in-RAM active-turn prototype & continuity tracker (prevents mid-sentence Unknown drops; never persisted)
"""
from dataclasses import dataclass, field
import time
from typing import Dict, List, Optional

import numpy as np

from app.core.audio.decode import normalize_loudness
from app.core.audio.quality import QualityReport
from app.core.embedding.embedder import extract_embedding, l2_normalize
from app.core.embedding.template_manager import UserTemplate
from app.core.matching.asnorm import apply_asnorm_to_candidates
from app.core.matching.decision import DecisionResult, decide_conversational_speaker
from app.core.matching.scoring import CandidateScore, cosine_similarity, score_all_templates
from app.core.security.antispoof import evaluate_spoof_risk


def extract_latest_turn_audio(
    audio: np.ndarray,
    vad_res,
    sr: int,
    pause_gap_sec: float = 0.35,
    max_turn_sec: float = 2.6,
) -> np.ndarray:
    """
    Isolate the latest contiguous speaker turn from VAD segments so a new speaker
    is embedded without blending into an earlier speaker's voice.
    """
    segs = getattr(vad_res, "segments", None) or []
    if not segs:
        return np.zeros(0, dtype=np.float32)

    chosen = [segs[-1]]
    dur = max(0.0, segs[-1]["end_sec"] - segs[-1]["start_sec"])
    for idx in range(len(segs) - 2, -1, -1):
        prev_s = segs[idx]
        next_s = chosen[0]
        gap = next_s["start_sec"] - prev_s["end_sec"]
        if gap >= 0.65 or (gap >= pause_gap_sec and dur >= 0.70):
            break
        chosen.insert(0, prev_s)
        dur += max(0.0, prev_s["end_sec"] - prev_s["start_sec"])
        if dur >= max_turn_sec:
            break

    pieces = []
    for s in chosen:
        s_i = max(0, int(s["start_sec"] * sr))
        e_i = min(len(audio), int(s["end_sec"] * sr))
        if e_i > s_i:
            pieces.append(audio[s_i:e_i])
    return np.concatenate(pieces).astype(np.float32) if pieces else np.zeros(0, dtype=np.float32)


def maybe_gentle_denoise(hp_audio: np.ndarray, sr: int, snr_db: float) -> np.ndarray:
    """
    Apply light spectral noise suppression only when SNR < 13.5 dB so steady fan/AC
    hum is attenuated without smoothing away speaker vocal-tract formants.
    """
    if snr_db >= 13.5 or len(hp_audio) < (sr // 2):
        return hp_audio
    try:
        import noisereduce as nr

        reduced = nr.reduce_noise(y=hp_audio, sr=sr, stationary=True, prop_decrease=0.42)
        return np.asarray(reduced, dtype=np.float32)
    except Exception:
        return hp_audio


@dataclass
class LiveTurnMatch:
    decision: DecisionResult
    spoof_risk: float
    match_mode: str = "instant"
    handoff_detected: bool = False
    speaker_diverged: bool = False
    trim_ring_samples: int = 0
    runner_up: Optional[Dict[str, object]] = None
    snr_db: float = 0.0
    speech_seconds: float = 0.0
    probe_vec: Optional[np.ndarray] = None
    session_speakers: List[Dict[str, object]] = field(default_factory=list)


class LiveSpeakerPipeline:
    """Stateful real-time speaker identification & acoustic continuity tracker (strictly in-RAM)."""

    def __init__(self) -> None:
        self.active_speaker_id: Optional[str] = None
        self.active_speaker_name: Optional[str] = None
        self.active_vec: Optional[np.ndarray] = None
        self.active_conf: float = 0.0
        self.last_active_ts: float = 0.0
        self._roster: Dict[str, Dict[str, object]] = {}
        # Hysteresis for replacing the active turn: a different enrolled speaker has to win two
        # windows in a row (or arrive clearly confident / after a real hand-off) before the acoustic
        # continuity track moves. One weak mis-match used to steal the turn instantly, which is what
        # made the live speaker name flip back and forth while one person was still talking.
        self._pending_switch_id: Optional[str] = None
        self._pending_switch_hits: int = 0

    def reset_active_turn(self) -> None:
        """Clear active turn lock after sustained silence without discarding session roster counts."""
        self.active_speaker_id = None
        self.active_speaker_name = None
        self.active_vec = None
        self.active_conf = 0.0
        self._pending_switch_id = None
        self._pending_switch_hits = 0

    def _record_roster_hit(self, speaker_id: str, speaker_name: str, conf: float) -> List[Dict[str, object]]:
        entry = self._roster.get(speaker_id)
        if entry is None:
            entry = {"speaker_id": speaker_id, "speaker_name": speaker_name, "hits": 0, "best_conf": conf}
            self._roster[speaker_id] = entry
        entry["hits"] = int(entry["hits"]) + 1
        entry["best_conf"] = round(max(float(entry["best_conf"]), float(conf)), 1)
        return sorted(self._roster.values(), key=lambda x: (-int(x["hits"]), -float(x["best_conf"])))

    def roster_snapshot(self) -> List[Dict[str, object]]:
        return sorted(self._roster.values(), key=lambda x: (-int(x["hits"]), -float(x["best_conf"])))

    def evaluate_window(
        self,
        turn_speech: np.ndarray,
        hp_win: np.ndarray,
        sr: int,
        templates: List[UserTemplate],
        q_rep: QualityReport,
        now_ts: Optional[float] = None,
    ) -> LiveTurnMatch:
        now = time.monotonic() if now_ts is None else now_ts
        snr_db = float(getattr(q_rep, "snr_db", 0.0) or 0.0)
        speech_secs = round(len(turn_speech) / float(sr), 2) if sr else 0.0

        denoised = maybe_gentle_denoise(turn_speech, sr=sr, snr_db=snr_db)
        norm_speech = normalize_loudness(denoised)
        spoof_res = evaluate_spoof_risk(hp_win, norm_speech, sr=sr)

        handoff_detected = False
        trim_ring_samples = 0
        match_mode = "instant"
        split_c = 1.0

        if len(norm_speech) >= int(1.30 * sr):
            seg_len = int(0.65 * sr)
            head_emb = extract_embedding(norm_speech[:seg_len], sr)
            tail_emb = extract_embedding(norm_speech[-seg_len:], sr)
            internal_sim = cosine_similarity(head_emb.vector, tail_emb.vector)
            split_c = round(internal_sim, 4)
            active_head_sim = cosine_similarity(head_emb.vector, self.active_vec) if self.active_vec is not None else 1.0
            active_tail_sim = cosine_similarity(tail_emb.vector, self.active_vec) if self.active_vec is not None else 1.0
            active_handoff = (
                self.active_speaker_id is not None
                and active_head_sim >= 0.72
                and active_tail_sim <= 0.42
                and internal_sim <= 0.62
            )

            if internal_sim < 0.50 or active_handoff:
                handoff_detected = True
                trim_ring_samples = int(1.05 * sr)
                probe_vec = tail_emb.vector
                split_c = 1.0  # pure tail segment
                match_mode = "handoff_trim"
                self.reset_active_turn()
            else:
                turn_emb = extract_embedding(norm_speech, sr)
                if cosine_similarity(turn_emb.vector, tail_emb.vector) >= 0.66:
                    probe_vec = l2_normalize(0.62 * turn_emb.vector + 0.38 * tail_emb.vector)
                    match_mode = "multi_scale"
                else:
                    probe_vec = turn_emb.vector
                split_c = min(split_c, float(turn_emb.split_consistency))
        else:
            turn_emb = extract_embedding(norm_speech, sr)
            probe_vec = turn_emb.vector
            split_c = float(turn_emb.split_consistency)

        cands: List[CandidateScore] = apply_asnorm_to_candidates(
            probe_vec,
            score_all_templates(probe_vec, templates),
        )
        dec = decide_conversational_speaker(
            cands,
            quality=q_rep,
            spoof_risk=spoof_res.spoof_risk,
            probe_consistency=split_c,
        )

        runner_up = None
        if len(cands) > 1 and cands[1].final_score >= 0.45:
            runner_up = {
                "speaker_id": cands[1].template.user_id,
                "speaker_name": cands[1].template.full_name,
                "score": round(cands[1].final_score, 3),
            }

        if dec.identified and dec.matched_user_id:
            if match_mode == "instant" and dec.confidence_pct >= 76.0:
                match_mode = "instant_lock"
            if self.active_speaker_id == dec.matched_user_id and self.active_vec is not None:
                if cosine_similarity(probe_vec, self.active_vec) >= 0.72:
                    self.active_vec = l2_normalize(0.75 * probe_vec + 0.25 * self.active_vec)
                self.active_conf = round(0.6 * dec.confidence_pct + 0.4 * self.active_conf, 1)
                self._pending_switch_id = None
                self._pending_switch_hits = 0
            else:
                # Guard the running track: hold the current speaker unless this really looks like a
                # new voice. "Really" = a confirmed hand-off, a confident match, the probe no longer
                # resembling the active voice, a stale track, or two consecutive windows agreeing.
                if self._pending_switch_id == dec.matched_user_id:
                    self._pending_switch_hits += 1
                else:
                    self._pending_switch_id = dec.matched_user_id
                    self._pending_switch_hits = 1
                track_sim = (
                    cosine_similarity(probe_vec, self.active_vec)
                    if (self.active_vec is not None and self.active_speaker_id is not None)
                    else 0.0
                )
                hold_active = (
                    self.active_speaker_id is not None
                    and self.active_vec is not None
                    and not handoff_detected
                    and (now - self.last_active_ts) <= 2.8
                    and dec.confidence_pct < 82.0
                    and track_sim >= 0.62
                    and self._pending_switch_hits < 2
                )
                if hold_active:
                    # Report the match as made, but do NOT move the acoustic track yet. The voter
                    # downstream applies the same hysteresis to what the user actually sees.
                    self.last_active_ts = now
                    roster = self._record_roster_hit(
                        self.active_speaker_id, self.active_speaker_name or "Speaker", self.active_conf
                    )
                    return LiveTurnMatch(
                        decision=dec,
                        spoof_risk=spoof_res.spoof_risk,
                        match_mode="switch_pending",
                        handoff_detected=False,
                        trim_ring_samples=trim_ring_samples,
                        runner_up=runner_up,
                        snr_db=snr_db,
                        speech_seconds=speech_secs,
                        probe_vec=probe_vec,
                        session_speakers=roster,
                    )
                self.active_speaker_id = dec.matched_user_id
                self.active_speaker_name = dec.matched_full_name
                self.active_vec = probe_vec.copy()
                self.active_conf = dec.confidence_pct
                self._pending_switch_id = None
                self._pending_switch_hits = 0
            self.last_active_ts = now
            roster = self._record_roster_hit(dec.matched_user_id, dec.matched_full_name or "Speaker", dec.confidence_pct)
            return LiveTurnMatch(
                decision=dec,
                spoof_risk=spoof_res.spoof_risk,
                match_mode=match_mode,
                handoff_detected=handoff_detected,
                trim_ring_samples=trim_ring_samples,
                runner_up=runner_up,
                snr_db=snr_db,
                speech_seconds=speech_secs,
                probe_vec=probe_vec,
                session_speakers=roster,
            )

        # Online Acoustic Continuity Hold (only for the immediately preceding verified turn within 2.8s)
        if (
            self.active_speaker_id is not None
            and self.active_vec is not None
            and not handoff_detected
            and (now - self.last_active_ts) <= 2.8
            and spoof_res.spoof_risk < 0.65
            and cands
        ):
            track_sim = cosine_similarity(probe_vec, self.active_vec)
            active_cand = next((c for c in cands if c.template.user_id == self.active_speaker_id), None)
            best_other = next((c for c in cands if c.template.user_id != self.active_speaker_id), None)
            other_score = best_other.final_score if best_other is not None else -1.0

            if (
                track_sim >= 0.68
                and active_cand is not None
                and active_cand.raw_score >= 0.40
                and active_cand.best_sample_score >= 0.45
                and (active_cand.final_score - other_score) >= 0.03
                and (not active_cand.asnorm_applied or active_cand.asnorm_z >= 2.0)
            ):
                cont_conf = round(max(72.0, min(94.0, 0.55 * self.active_conf + 0.45 * (74.0 + (track_sim - 0.68) * 75.0))), 1)
                self.last_active_ts = now
                cont_dec = DecisionResult(
                    decision="ACCEPT",
                    identified=True,
                    matched_user_id=self.active_speaker_id,
                    matched_username=active_cand.template.username,
                    matched_full_name=self.active_speaker_name or active_cand.template.full_name,
                    confidence_pct=cont_conf,
                    final_score=active_cand.final_score,
                    raw_score=active_cand.raw_score,
                    asnorm_z=active_cand.asnorm_z,
                    second_best_score=other_score if best_other is not None else 0.0,
                    margin=round(active_cand.final_score - other_score, 4) if best_other is not None else 1.0,
                    threshold_used=dec.threshold_used,
                    quality_score=dec.quality_score,
                    liveness_ok=True,
                    spoof_risk=spoof_res.spoof_risk,
                    reason_codes=["CONTINUITY_CONFIRMED"],
                    message=f"Speaker identified as {self.active_speaker_name}.",
                )
                roster = self._record_roster_hit(
                    self.active_speaker_id,
                    self.active_speaker_name or active_cand.template.full_name,
                    cont_conf,
                )
                return LiveTurnMatch(
                    decision=cont_dec,
                    spoof_risk=spoof_res.spoof_risk,
                    match_mode="continuity_lock",
                    handoff_detected=False,
                    trim_ring_samples=0,
                    runner_up=runner_up,
                    snr_db=snr_db,
                    speech_seconds=speech_secs,
                    probe_vec=probe_vec,
                    session_speakers=roster,
                )

            speaker_diverged = False
            if track_sim < 0.58:
                # Clearly a different voice (or stranger) — drop prior active turn immediately
                self.reset_active_turn()
                speaker_diverged = True

        else:
            speaker_diverged = False

        return LiveTurnMatch(
            decision=dec,
            spoof_risk=spoof_res.spoof_risk,
            match_mode="unknown",
            handoff_detected=handoff_detected,
            speaker_diverged=speaker_diverged,
            trim_ring_samples=trim_ring_samples,
            runner_up=runner_up,
            snr_db=snr_db,
            speech_seconds=speech_secs,
            probe_vec=probe_vec,
            session_speakers=self.roster_snapshot(),
        )
