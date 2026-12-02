"""
scripts/evaluate.py
Run speaker identification evaluation over <dataset_dir>/<speaker>/*.wav:
prints accuracy, FAR, FRR, EER, minDCF, latency stats, confusion matrix,
and writes a self-contained offline HTML evaluation report.
Usage: python scripts/evaluate.py --dataset data/eval --out logs/eval_report.html
"""
import argparse
import os
import sys
import time
from typing import Dict, List

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


def evaluate_dataset(dataset_dir: str, out_html: str = "logs/eval_report.html"):
    from sklearn.metrics import confusion_matrix
    from app.config.settings import get_config
    from app.core.embedding.embedder import compute_centroid
    from app.core.embedding.template_manager import UserTemplate
    from app.core.matching.asnorm import apply_asnorm_to_candidates
    from app.core.matching.calibration import compute_biometric_metrics
    from app.core.matching.scoring import score_all_templates
    from scripts.calibrate import load_dataset_embeddings

    cfg = get_config()["matching"]
    thresh = float(cfg["similarity_threshold"])

    by_spk = load_dataset_embeddings(dataset_dir)
    speakers = sorted(by_spk.keys())
    if len(speakers) < 2:
        raise RuntimeError("Need at least 2 speakers in dataset directory.")

    templates: List[UserTemplate] = []
    probes = []
    for spk in speakers:
        vecs = by_spk[spk]
        split = max(1, len(vecs) // 2)
        templates.append(UserTemplate(
            user_id=spk, username=spk, full_name=spk,
            role="employee", department="eval",
            centroid=compute_centroid(vecs[:split]),
            samples=vecs[:split],
        ))
        for pv in vecs[split:]:
            probes.append((spk, pv))

    y_true, y_pred = [], []
    genuine_scores, impostor_scores, latencies_ms = [], [], []

    for true_spk, pv in probes:
        t0 = time.perf_counter()
        cands = score_all_templates(pv, templates)
        cands = apply_asnorm_to_candidates(pv, cands)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        for c in cands:
            if c.template.user_id == true_spk:
                genuine_scores.append(c.final_score)
            else:
                impostor_scores.append(c.final_score)

        best = cands[0]
        pred_spk = best.template.user_id if best.final_score >= thresh else "UNKNOWN"
        y_true.append(true_spk)
        y_pred.append(pred_spk)

    acc = float(np.mean([t == p for t, p in zip(y_true, y_pred)]))
    metrics = compute_biometric_metrics(genuine_scores, impostor_scores)
    far_at_cfg = float(np.mean(np.asarray(impostor_scores) >= thresh))
    frr_at_cfg = float(np.mean(np.asarray(genuine_scores) < thresh))

    labels = speakers + (["UNKNOWN"] if "UNKNOWN" in y_pred else [])
    cm = confusion_matrix(y_true, y_pred, labels=labels)

    print(f"Top-1 Identification Accuracy @ {thresh}: {acc*100:.2f}%")
    print(f"Operating FAR={far_at_cfg*100:.2f}% | FRR={frr_at_cfg*100:.2f}% | EER={metrics.eer*100:.2f}% | minDCF={metrics.min_dcf:.4f}")
    print(f"Avg scoring latency: {np.mean(latencies_ms):.2f} ms")

    os.makedirs(os.path.dirname(os.path.abspath(out_html)), exist_ok=True)
    cm_rows = "".join(
        "<tr><th>" + lbl + "</th>" + "".join(f"<td>{int(v)}</td>" for v in row) + "</tr>"
        for lbl, row in zip(labels, cm)
    )
    html = f"""<!DOCTYPE html>
<html><head><meta charset='utf-8'><title>VoiceManager Evaluation Report</title>
<style>
body{{font-family:system-ui,sans-serif;background:#faf8f5;color:#1c1917;padding:2rem;max-width:960px;margin:auto}}
.card{{background:#fff;border:1px solid #e7e5e4;border-radius:14px;padding:1.4rem;margin-bottom:1.2rem}}
h1{{color:#14532d}}
table{{border-collapse:collapse;width:100%}} th,td{{border:1px solid #e7e5e4;padding:.5rem;text-align:center}}
th{{background:#f5f5f4}}
</style></head><body>
<h1>VoiceManager Speaker Evaluation Report</h1>
<div class='card'>
  <p><b>Configured Threshold:</b> {thresh:.4f} &nbsp;|&nbsp; <b>Top-1 Accuracy:</b> {acc*100:.2f}%</p>
  <p><b>FAR:</b> {far_at_cfg*100:.2f}% &nbsp;|&nbsp; <b>FRR:</b> {frr_at_cfg*100:.2f}% &nbsp;|&nbsp;
     <b>EER:</b> {metrics.eer*100:.2f}% &nbsp;|&nbsp; <b>minDCF:</b> {metrics.min_dcf:.4f}</p>
  <p><b>Note:</b> 100% accuracy is impossible; metrics reflect tested conditions only.</p>
</div>
<div class='card'><h2>Confusion Matrix</h2>
<table><tr><th>True \\ Pred</th>{''.join(f'<th>{l}</th>' for l in labels)}</tr>{cm_rows}</table>
</div></body></html>"""
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"HTML report written -> {out_html}")
    return {"accuracy": acc, "far": far_at_cfg, "frr": frr_at_cfg, "eer": metrics.eer, "min_dcf": metrics.min_dcf}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", required=True)
    p.add_argument("--out", default="logs/eval_report.html")
    args = p.parse_args()
    evaluate_dataset(args.dataset, args.out)
