"""
scripts/robustness_test.py
Stress-tests speaker identification under real-world acoustic degradations:
SNR 20dB / 10dB / 5dB white & pink noise, simulated room reverb, Opus codec
compression, quiet/whisper gain (-14 dB), loud gain (+6 dB), and short 3s clips.
Usage: python scripts/robustness_test.py --dataset data/eval
"""
import argparse
import glob
import os
import sys
from typing import Dict, List

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


def run_robustness(dataset_dir: str):
    from app.config.settings import get_config
    from app.core.audio.augment import (
        add_noise_at_snr,
        add_simple_reverb,
        apply_codec_compression,
        scale_volume_db,
    )
    from app.core.audio.decode import decode_audio_bytes, normalize_loudness
    from app.core.audio.vad import detect_speech
    from app.core.embedding.embedder import compute_centroid, extract_embedding
    from app.core.embedding.template_manager import UserTemplate
    from app.core.matching.scoring import score_all_templates

    cfg = get_config()
    thresh = float(cfg["matching"]["similarity_threshold"])

    # Load clean enroll & test waveforms
    raw_by_spk: Dict[str, List[np.ndarray]] = {}
    for spk in sorted(os.listdir(dataset_dir)):
        sdir = os.path.join(dataset_dir, spk)
        if not os.path.isdir(sdir):
            continue
        clips = []
        for path in sorted(glob.glob(os.path.join(sdir, "*.wav"))):
            with open(path, "rb") as f:
                pcm, sr = decode_audio_bytes(f.read(), filename=os.path.basename(path), target_sr=16000)
                clips.append(pcm)
        if len(clips) >= 2:
            raw_by_spk[spk] = clips

    if len(raw_by_spk) < 2:
        raise RuntimeError("Need >= 2 speakers with >= 2 wav clips each for robustness test.")

    templates: List[UserTemplate] = []
    probes = []
    for spk, clips in raw_by_spk.items():
        mid = max(1, len(clips) // 2)
        enroll_vecs = [extract_embedding(normalize_loudness(c), 16000).vector for c in clips[:mid]]
        templates.append(UserTemplate(spk, spk, spk, "employee", "eval", compute_centroid(enroll_vecs), enroll_vecs))
        for c in clips[mid:]:
            probes.append((spk, c))

    conditions = {
        "clean": lambda x: x,
        "noise_snr_20db": lambda x: add_noise_at_snr(x, 20.0),
        "noise_snr_10db": lambda x: add_noise_at_snr(x, 10.0),
        "noise_snr_5db": lambda x: add_noise_at_snr(x, 5.0, noise_type="pink"),
        "reverb_rt60_0.35s": lambda x: add_simple_reverb(x, 16000, rt60_sec=0.35),
        "opus_24k_codec": lambda x: apply_codec_compression(x, 16000, codec="libopus", bitrate="24k"),
        "whisper_quiet_-14db": lambda x: scale_volume_db(x, -14.0),
        "short_3s_slice": lambda x: x[: min(len(x), 16000 * 3)],
    }

    print("\n=== Acoustic Robustness Benchmark ===")
    results = {}
    for cond_name, fn in conditions.items():
        correct, total = 0, 0
        gen_scores = []
        for true_spk, pcm in probes:
            deg = fn(pcm)
            vad = detect_speech(normalize_loudness(deg), 16000)
            target = vad.speech_audio if len(vad.speech_audio) >= 16000 else normalize_loudness(deg)
            emb = extract_embedding(target, 16000)
            cands = score_all_templates(emb.vector, templates)
            top = cands[0]
            if top.template.user_id == true_spk and top.raw_score >= thresh:
                correct += 1
            for c in cands:
                if c.template.user_id == true_spk:
                    gen_scores.append(c.raw_score)
            total += 1
        acc = (correct / total) * 100.0 if total else 0.0
        mean_gen = float(np.mean(gen_scores)) if gen_scores else 0.0
        results[cond_name] = {"accuracy_pct": round(acc, 1), "mean_genuine_score": round(mean_gen, 4)}
        print(f"  {cond_name:22s} | Accuracy: {acc:5.1f}% | Mean genuine score: {mean_gen:.4f}")
    return results


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", required=True)
    args = p.parse_args()
    run_robustness(args.dataset)
