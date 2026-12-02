"""
app/core/live/diarization.py
Speaker diarization WITHOUT gated models:
  Silero VAD -> sliding-window ECAPA-TDNN embeddings -> cosine AgglomerativeClustering
  -> 1:N template identification per cluster + overlapping/low-confidence flagging
  -> per-speaker Whisper EN/HI/GU -> English translation & summary.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
from sklearn.cluster import AgglomerativeClustering

from app.config.settings import get_config
from app.core.audio.vad import detect_speech
from app.core.embedding.embedder import compute_centroid, extract_embedding
from app.core.embedding.template_manager import UserTemplate
from app.core.matching.asnorm import apply_asnorm_to_candidates
from app.core.matching.decision import decide_conversational_speaker
from app.core.matching.scoring import score_all_templates
from app.services.whisper_service import transcribe_to_english


@dataclass
class DiarizedSegment:
    start_sec: float
    end_sec: float
    cluster_id: int
    speaker_id: Optional[str]
    speaker_name: str
    identified: bool
    confidence_pct: float
    raw_score: float
    overlap_suspected: bool = False
    low_confidence: bool = False
    english_text: str = ""
    source_language: str = "en"


def diarize_audio(
    clean_audio: np.ndarray,
    sr: int,
    templates: List[UserTemplate],
    language_hint: Optional[str] = None,
) -> List[DiarizedSegment]:
    """
    Segment multi-speaker audio using Silero VAD + sliding 2.5s windows (1.25s step),
    cluster embeddings with AgglomerativeClustering, identify speakers, and transcribe to English.
    """
    cfg = get_config()
    live_cfg = cfg.get("live", {})
    match_cfg = cfg["matching"]

    accept_th = float(match_cfg["similarity_threshold"])
    single_user_floor = float(match_cfg.get("single_user_safety_floor", 0.68))
    raw_floor = float(match_cfg.get("raw_score_floor", 0.56))
    sample_floor = float(match_cfg.get("min_sample_consensus_score", 0.52))
    min_margin = float(match_cfg.get("min_margin_vs_second_best", 0.08))
    cluster_dist_th = float(live_cfg.get("diarization_cluster_threshold", 0.32))

    vad = detect_speech(clean_audio, sr=sr, threshold=0.38)
    if not vad.segments:
        return []

    # Merge ultra-brief breath/comma pauses (<= 0.35s) so single sentences aren't torn on micro-pauses
    merged_segs: List[Dict[str, float]] = []
    for seg in vad.segments:
        if merged_segs and (seg["start_sec"] - merged_segs[-1]["end_sec"]) <= 0.35:
            merged_segs[-1]["end_sec"] = max(merged_segs[-1]["end_sec"], seg["end_sec"])
        else:
            merged_segs.append({"start_sec": seg["start_sec"], "end_sec": seg["end_sec"]})

    win_samples = int(2.4 * sr)
    step_samples = int(1.1 * sr)
    min_win_samples = int(0.75 * sr)

    windows: List[dict] = []
    for seg in merged_segs:
        s_idx = int(seg["start_sec"] * sr)
        e_idx = int(seg["end_sec"] * sr)
        if e_idx - s_idx < min_win_samples:
            continue
        if e_idx - s_idx <= win_samples:
            emb = extract_embedding(clean_audio[s_idx:e_idx], sr=sr)
            windows.append({"s": s_idx, "e": e_idx, "vec": emb.vector, "split": emb.split_consistency})
        else:
            pos = s_idx
            while pos + min_win_samples <= e_idx:
                end = min(e_idx, pos + win_samples)
                if end - pos < min_win_samples:
                    break
                emb = extract_embedding(clean_audio[pos:end], sr=sr)
                windows.append({"s": pos, "e": end, "vec": emb.vector, "split": emb.split_consistency})
                if end == e_idx:
                    break
                pos += step_samples

    if not windows:
        # Fallback if all speech fragments were slightly shorter than min window
        if len(vad.speech_audio) >= int(sr * 1.0):
            emb = extract_embedding(vad.speech_audio, sr=sr)
            windows.append({"s": 0, "e": len(clean_audio), "vec": emb.vector, "split": emb.split_consistency})
        else:
            return []

    # Agglomerative clustering with cosine distance
    if len(windows) == 1:
        labels = np.array([0])
    else:
        mat = np.stack([w["vec"] for w in windows], axis=0)
        try:
            clustering = AgglomerativeClustering(
                n_clusters=None,
                metric="cosine",
                linkage="average",
                distance_threshold=cluster_dist_th,
            )
            labels = clustering.fit_predict(mat)
        except Exception:
            labels = np.zeros(len(windows), dtype=int)

    # Identify each cluster against enrolled templates with multi-gate verification
    cluster_identity: Dict[int, dict] = {}
    unknown_counter = 0
    for cid in sorted(set(int(x) for x in labels)):
        c_idxs = [i for i, lbl in enumerate(labels) if int(lbl) == cid]
        c_vecs = [windows[i]["vec"] for i in c_idxs]
        c_cent = compute_centroid(c_vecs)
        cluster_coh = float(min(np.dot(v, c_cent) for v in c_vecs)) if len(c_vecs) > 1 else 1.0
        splits = [float(windows[i].get("split", 1.0)) for i in c_idxs]
        median_split = float(np.median(splits)) if splits else 1.0
        if templates:
            cands = score_all_templates(c_cent, templates)
            cands = apply_asnorm_to_candidates(c_cent, cands)
            top = cands[0]
            second_score = cands[1].final_score if len(cands) > 1 else -1.0
            margin = top.final_score - second_score if len(cands) > 1 else 1.0
            dec = decide_conversational_speaker(
                cands,
                probe_consistency=median_split,
            )
            overlap_flag = bool(
                (len(cands) > 1 and second_score >= 0.45 and margin < min_margin)
                or cluster_coh < 0.50
                or median_split < 0.32
            )
            if dec.identified:
                cluster_identity[cid] = {
                    "speaker_id": dec.matched_user_id,
                    "speaker_name": dec.matched_full_name,
                    "identified": True,
                    "confidence_pct": dec.confidence_pct,
                    "raw_score": top.raw_score,
                    "overlap": overlap_flag,
                    "low_conf": overlap_flag,
                }
                continue
            else:
                unknown_counter += 1
                cluster_identity[cid] = {
                    "speaker_id": None,
                    "speaker_name": f"Unknown Speaker {unknown_counter}",
                    "identified": False,
                    "confidence_pct": dec.confidence_pct,
                    "raw_score": top.raw_score,
                    "overlap": overlap_flag,
                    "low_conf": True,
                }
        else:
            unknown_counter += 1
            cluster_identity[cid] = {
                "speaker_id": None,
                "speaker_name": f"Unknown Speaker {unknown_counter}",
                "identified": False,
                "confidence_pct": 0.0,
                "raw_score": 0.0,
                "overlap": False,
                "low_conf": True,
            }

    # Merge contiguous windows with the same speaker label into turns
    turns: List[dict] = []
    for i, w in enumerate(windows):
        cid = int(labels[i])
        ident = cluster_identity[cid]
        if turns and turns[-1]["speaker_name"] == ident["speaker_name"] and (w["s"] / sr - turns[-1]["e"] / sr) <= 1.5:
            turns[-1]["e"] = max(turns[-1]["e"], w["e"])
        else:
            turns.append({
                "s": w["s"],
                "e": w["e"],
                "cid": cid,
                **ident,
            })

    # Transcribe & translate each turn cleanly to English
    result_segments: List[DiarizedSegment] = []
    for t in turns:
        seg_audio = clean_audio[t["s"]: t["e"]]
        tr = transcribe_to_english(seg_audio, sr=sr, language_hint=language_hint)
        result_segments.append(
            DiarizedSegment(
                start_sec=round(t["s"] / float(sr), 2),
                end_sec=round(t["e"] / float(sr), 2),
                cluster_id=t["cid"],
                speaker_id=t["speaker_id"],
                speaker_name=t["speaker_name"],
                identified=t["identified"],
                confidence_pct=t["confidence_pct"],
                raw_score=t["raw_score"],
                overlap_suspected=t["overlap"],
                low_confidence=t["low_conf"],
                english_text=tr.english_text,
                source_language=tr.detected_language,
            )
        )

    return result_segments
