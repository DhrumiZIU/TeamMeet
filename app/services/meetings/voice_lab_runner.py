"""
Voice Lab calibration runner — executed as a SUBPROCESS (argument list + timeout, never shell=True) by
app/services/meetings/voice_lab.py so a slow run can be killed. It wraps the unchanged scripts:

  scripts/calibrate.py::run_calibration(dataset, None, save=False)   (save is ALWAYS False — never auto-apply)
  scripts/evaluate.py::evaluate_dataset(dataset, out_html)

and writes metrics + FAR/FRR curves + DET points (probit axes) as JSON to --out.
Usage: python -m app.services.meetings.voice_lab_runner --dataset <dir> --kind both --out <file.json>
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile


def _probit(p: float) -> float:
    from scipy.stats import norm
    p = min(max(float(p), 1e-4), 1 - 1e-4)
    return float(norm.ppf(p))


def run(dataset: str, kind: str) -> dict:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    if root not in sys.path:
        sys.path.insert(0, root)
    out: dict = {"dataset": os.path.basename(dataset.rstrip("/")), "kind": kind}
    log = io.StringIO()
    if kind in ("calibrate", "both"):
        from scripts.calibrate import run_calibration
        with contextlib.redirect_stdout(log):
            m = run_calibration(dataset, None, False)
        out["calibration"] = {
            "eer": m.eer, "eer_threshold": m.eer_threshold, "min_dcf": m.min_dcf,
            "min_dcf_threshold": m.min_dcf_threshold, "threshold_at_target_far": m.threshold_at_target_far,
            "far_at_target": m.far_at_target, "frr_at_target": m.frr_at_target,
            "curve": {"thresholds": m.thresholds, "far": m.fars, "frr": m.frrs},
            "det": [{"far": fa, "frr": fr, "x": round(_probit(fa), 4), "y": round(_probit(fr), 4)}
                    for fa, fr in zip(m.fars, m.frrs)],
        }
    if kind in ("evaluate", "both"):
        from scripts.evaluate import evaluate_dataset
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(log):
            res = evaluate_dataset(dataset, os.path.join(td, "eval_report.html"))
        out["evaluation"] = {k: round(float(v), 4) for k, v in res.items()}
    out["log_tail"] = log.getvalue()[-2000:]
    return out


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", required=True)
    p.add_argument("--kind", choices=("calibrate", "evaluate", "both"), default="both")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    try:
        result = run(a.dataset, a.kind)
        status = 0
    except Exception as exc:  # reported to the parent as a failed run
        result = {"error": f"{type(exc).__name__}: {exc}"[:500]}
        status = 2
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f)
    return status


if __name__ == "__main__":
    sys.exit(main())
