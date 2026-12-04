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
from app.services.whisper_service import detect_dominant_language, transcribe_meeting_timed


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
    # v3 additive: how much of this turn's audio actually carried attributed speech, used to flag
    # turns that should be reviewed before their tasks are trusted.
    text_coverage: float = 1.0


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

    # Agglomerative clustering with cosine distance.
    #
    # The old threshold (0.32) was far too tight for ECAPA embeddings taken from short sliding
    # windows: the same person's windows differ enough that a two-speaker stand-up split into NINE
    # clusters, which meant nine "Unknown Speaker N" identities and turns that never merged.
    # A looser threshold plus the stray-window absorption below recovers the true speaker count.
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
        labels = _absorb_stray_clusters(labels, mat, min_windows=int(live_cfg.get("min_cluster_windows", 2)))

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

    # ── Build a clean, NON-OVERLAPPING speaker timeline ──────────────────────
    # The windows above slide (2.4 s wide, 1.1 s apart), so consecutive windows share audio. The
    # old code merged them only when the speaker NAME matched, which never happened for unenrolled
    # people (every cluster got a distinct "Unknown Speaker N"). The result was overlapping turns
    # whose audio was transcribed two or three times — a six-turn stand-up came out as fifteen
    # fragments with duplicated words, which then fed the summary and the task extractor.
    #
    # Here the labels are smoothed, merged by CLUSTER, and each turn is cut at the midpoint between
    # neighbouring windows, so every instant of audio belongs to exactly one speaker.
    labels = _smooth_labels([int(x) for x in labels])

    turns: List[dict] = []
    for i, w in enumerate(windows):
        cid = int(labels[i])
        start = w["s"] if not turns else max(w["s"], turns[-1]["e"])
        end = w["e"]
        if i + 1 < len(windows) and int(labels[i + 1]) != cid:
            # Speaker changes next window: cut at the midpoint of the shared audio.
            nxt = windows[i + 1]
            if nxt["s"] < w["e"]:
                end = (nxt["s"] + w["e"]) // 2
        if turns and turns[-1]["cid"] == cid and (start - turns[-1]["e"]) <= int(1.5 * sr):
            turns[-1]["e"] = max(turns[-1]["e"], end)
            continue
        if end <= start:
            continue
        turns.append({"s": start, "e": end, "cid": cid, **cluster_identity[cid]})

    if not turns:
        return []

    # ── ONE transcription pass over the whole meeting ────────────────────────
    # Whisper sees the full conversation instead of isolated 2 s clips: far better accuracy (real
    # context, stable language) and far less work (one invocation instead of one per turn).
    hint = language_hint
    if hint is None:
        detected, _prob = detect_dominant_language(clean_audio, sr=sr)
        hint = detected
    transcript = transcribe_meeting_timed(clean_audio, sr=sr, language_hint=hint)

    # ── Attribute each transcript segment to the speaker talking at that time ─
    result_segments: List[DiarizedSegment] = []
    for t in turns:
        t_start, t_end = t["s"] / float(sr), t["e"] / float(sr)
        text, covered = _text_for_span(transcript.segments, t_start, t_end)
        result_segments.append(
            DiarizedSegment(
                start_sec=round(t_start, 2),
                end_sec=round(t_end, 2),
                cluster_id=t["cid"],
                speaker_id=t["speaker_id"],
                speaker_name=t["speaker_name"],
                identified=t["identified"],
                confidence_pct=t["confidence_pct"],
                raw_score=t["raw_score"],
                overlap_suspected=t["overlap"],
                low_confidence=t["low_conf"] or covered < 0.35,
                english_text=text,
                source_language=transcript.detected_language,
                text_coverage=round(covered, 3),
            )
        )

    # Drop turns that carried no speech at all, and fold a turn's text into the previous turn when
    # the same speaker continues (so each person's words stay in one readable block).
    merged: List[DiarizedSegment] = []
    for seg in result_segments:
        if not seg.english_text:
            continue
        if merged and merged[-1].speaker_name == seg.speaker_name and merged[-1].identified == seg.identified:
            prev = merged[-1]
            prev.end_sec = seg.end_sec
            prev.english_text = (prev.english_text + " " + seg.english_text).strip()
            prev.overlap_suspected = prev.overlap_suspected or seg.overlap_suspected
            prev.low_confidence = prev.low_confidence or seg.low_confidence
            continue
        merged.append(seg)
    return merged


def _absorb_stray_clusters(labels, mat, min_windows: int = 2):
    """Fold tiny clusters into the nearest real one.

    A window that straddles a speaker change often lands in a cluster of its own. Left alone it
    becomes a phantom "Unknown Speaker", splits the surrounding turn in two, and its audio gets
    attributed to nobody. Any cluster smaller than `min_windows` is therefore reassigned, window by
    window, to whichever surviving cluster centroid it is closest to.
    """
    labels = np.asarray(labels).astype(int)
    uniq, counts = np.unique(labels, return_counts=True)
    keep = uniq[counts >= max(1, min_windows)]
    if keep.size == 0 or keep.size == uniq.size:
        return labels
    centroids = {}
    for c in keep:
        vecs = mat[labels == c]
        cen = vecs.mean(axis=0)
        n = np.linalg.norm(cen)
        centroids[int(c)] = cen / n if n else cen
    for i, lbl in enumerate(labels):
        if lbl in centroids:
            continue
        v = mat[i]
        nv = np.linalg.norm(v)
        v = v / nv if nv else v
        labels[i] = max(centroids.items(), key=lambda kv: float(np.dot(v, kv[1])))[0]
    return labels


def _smooth_labels(labels: List[int], radius: int = 1) -> List[int]:
    """Median-filter the per-window cluster labels.

    Sliding windows that straddle a speaker change get an unstable label; a single flipped window in
    the middle of someone's sentence used to split it into three turns. Replacing each label with
    the most common one in its neighbourhood removes those one-window blips without moving genuine
    speaker boundaries, which last many windows.
    """
    if len(labels) < 3:
        return list(labels)
    out = list(labels)
    for i in range(len(labels)):
        lo, hi = max(0, i - radius), min(len(labels), i + radius + 1)
        window = labels[lo:hi]
        if len(window) < 3:
            continue
        counts: Dict[int, int] = {}
        for v in window:
            counts[v] = counts.get(v, 0) + 1
        best = max(counts.items(), key=lambda kv: (kv[1], kv[0] == labels[i]))
        if best[1] > len(window) // 2:
            out[i] = best[0]
    return out


def _text_for_span(segments, start: float, end: float, min_overlap: float = 0.5):
    """Text of the transcript segments that fall inside [start, end].

    A transcript segment belongs to a turn when most of its duration sits inside that turn, so each
    sentence is claimed exactly once even though turn edges and sentence edges never line up.
    Returns (text, coverage) where coverage is the share of the turn that carried attributed speech
    — a low value means the turn was mostly silence or was transcribed under a neighbour, which is
    worth flagging rather than trusting.
    """
    span = max(1e-6, end - start)
    picked, covered = [], 0.0
    for seg in segments:
        s_dur = max(1e-6, seg.end - seg.start)
        overlap = min(end, seg.end) - max(start, seg.start)
        if overlap <= 0:
            continue
        if (overlap / s_dur) >= min_overlap:
            picked.append(seg.text)
            covered += overlap
    return " ".join(p for p in picked if p).strip(), min(1.0, covered / span)
