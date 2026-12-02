"""
scripts/calibrate.py
Given labelled audio organized as <dataset_dir>/<speaker_id>/*.wav:
1. Splits each speaker's recordings into enrollment (first N) and probe utterances.
2. Evaluates all genuine and impostor trials with AS-Norm (when cohort exists).
3. Computes FAR, FRR, EER, minDCF, and DET curve.
4. Automatically picks threshold for FAR <= target_far (default 1%) and writes to
   config/config.json (or config/device_profiles.json when --device is passed).

Usage: python scripts/calibrate.py --dataset data/eval [--device laptop_mic] [--save]
"""
import argparse
import glob
import os
import sys
from typing import Dict, List, Tuple

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


def load_dataset_embeddings(dataset_dir: str) -> Dict[str, List[np.ndarray]]:
    from app.core.audio.preprocess import process_audio_bytes
    from app.core.embedding.embedder import extract_embedding

    by_speaker: Dict[str, List[np.ndarray]] = {}
    for spk in sorted(os.listdir(dataset_dir)):
        spk_dir = os.path.join(dataset_dir, spk)
        if not os.path.isdir(spk_dir):
            continue
        files = sorted(glob.glob(os.path.join(spk_dir, "*.wav")) + glob.glob(os.path.join(spk_dir, "*.webm")))
        vecs = []
        for path in files:
            with open(path, "rb") as f:
                raw = f.read()
            prep = process_audio_bytes(raw, filename=os.path.basename(path), min_speech_seconds=1.5)
            if len(prep.speech_audio) < 8000:
                continue
            emb = extract_embedding(prep.speech_audio, sr=prep.sample_rate)
            vecs.append(emb.vector)
        if len(vecs) >= 2:
            by_speaker[spk] = vecs
    return by_speaker


def run_calibration(dataset_dir: str, device_key: str | None = None, save: bool = False):
    from app.config.settings import (
        get_config,
        get_device_profiles,
        save_config,
        save_device_profiles,
    )
    from app.core.embedding.embedder import compute_centroid
    from app.core.embedding.template_manager import UserTemplate
    from app.core.matching.asnorm import apply_asnorm_to_candidates
    from app.core.matching.calibration import compute_biometric_metrics
    from app.core.matching.scoring import score_against_template

    by_spk = load_dataset_embeddings(dataset_dir)
    if len(by_spk) < 2:
        raise RuntimeError("Need at least 2 speakers with >= 2 valid audio files each.")

    templates: Dict[str, UserTemplate] = {}
    probes: List[Tuple[str, np.ndarray]] = []
    for spk, vecs in by_spk.items():
        n_enroll = max(1, len(vecs) // 2)
        enroll_vecs = vecs[:n_enroll]
        probe_vecs = vecs[n_enroll:]
        templates[spk] = UserTemplate(
            user_id=spk,
            username=spk,
            full_name=spk,
            role="employee",
            department="eval",
            centroid=compute_centroid(enroll_vecs),
            samples=enroll_vecs,
        )
        for pv in probe_vecs:
            probes.append((spk, pv))

    genuine_scores: List[float] = []
    impostor_scores: List[float] = []
    for true_spk, pv in probes:
        for tpl_spk, tpl in templates.items():
            cand = score_against_template(pv, tpl)
            cands = apply_asnorm_to_candidates(pv, [cand])
            score = cands[0].final_score
            if true_spk == tpl_spk:
                genuine_scores.append(score)
            else:
                impostor_scores.append(score)

    metrics = compute_biometric_metrics(genuine_scores, impostor_scores)
    print("\n=== Biometric Calibration Results ===")
    print(f"Speakers: {len(by_spk)} | Genuine trials: {len(genuine_scores)} | Impostor trials: {len(impostor_scores)}")
    print(f"EER                  : {metrics.eer * 100:.2f}% (threshold={metrics.eer_threshold:.4f})")
    print(f"minDCF               : {metrics.min_dcf:.4f} (threshold={metrics.min_dcf_threshold:.4f})")
    print(f"Calibrated Threshold : {metrics.threshold_at_target_far:.4f} (FAR={metrics.far_at_target*100:.2f}%, FRR={metrics.frr_at_target*100:.2f}%)")

    if save:
        if device_key:
            dp = get_device_profiles()
            dp.setdefault("profiles", {})[device_key] = {
                "similarity_threshold": metrics.threshold_at_target_far,
                "quality_min": dp["default"].get("quality_min", 55),
                "sample_rate": 16000,
                "calibrated_eer": metrics.eer,
                "calibrated_min_dcf": metrics.min_dcf,
            }
            save_device_profiles(dp)
            print(f"Saved per-device threshold to config/device_profiles.json under '{device_key}'.")
        else:
            cfg = get_config()
            cfg["matching"]["similarity_threshold"] = metrics.threshold_at_target_far
            cfg["matching"]["step_up_threshold"] = round(max(0.1, metrics.threshold_at_target_far - 0.08), 4)
            save_config(cfg)
            print("Updated similarity_threshold & step_up_threshold in config/config.json.")
    return metrics


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", required=True, help="Directory with <speaker>/*.wav")
    p.add_argument("--device", default=None, help="Optional device profile name")
    p.add_argument("--save", action="store_true", help="Persist calibrated threshold to config")
    args = p.parse_args()
    run_calibration(args.dataset, args.device, args.save)
